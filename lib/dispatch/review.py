from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Protocol, runtime_checkable

from lib.dispatch.helpers import (
    _comment_link,
    _comment_order,
    _is_full_sha,
    _is_patch_id,
    _matching_head,
    _round_number,
    verdict_blocking,
)
from lib.dispatch.rebase import answers_rebase_review
from lib.dispatch.types import Comment, ReviewActions, RoundGrant, TrackedTicket
from lib.dispatch.verdict.convergence import (
    Continue,
    ConvergencePolicy,
    Stalled,
    cap_grant,
    grant_reason,
    policy_name,
    stop_policy,
)
from lib.dispatch.verdict.repeat import ACCEPTED_REVISE_OUTCOMES, Stop, StopRecord
from lib.handoff import HandoffError, parse_comment
from lib.queue import SQLiteJobQueue
from lib.rule_engine import (
    Escalate,
    FindingId,
    Grant,
    Land,
    PatchState,
    Ruling,
    Site,
    StopFacts,
    Wait,
    comment_id,
    convergence_cap_ruling,
    decide,
    finding_id,
)

OUTCOME_COLUMN = {Grant: "granted", Land: "landed", Wait: "waiting", Escalate: "escalated"}
_CAPPED_DETAIL = {"capped": "review round cap reached", "stalled": "review not converging"}


@dataclass(frozen=True)
class DecisionMeta:
    head: str | None = None
    prior_blocking_count: int | None = None
    current_blocking_count: int | None = None


@dataclass(frozen=True)
class VerdictSnapshot:
    meta: DecisionMeta
    finding_ids: tuple[FindingId, ...]
    patch_state: PatchState


@dataclass(frozen=True)
class _EarlierVerdict:
    round: int
    order: tuple[float, int, int | str]
    head: str | None
    blocking_count: int | None


@dataclass(frozen=True)
class _RecordedDecision:
    head: str | None
    outcome: str
    finding_ids: tuple[str, ...]
    current_blocking_count: int | None


@dataclass(frozen=True)
class _TicketHeadIndex:
    by_handoff: Mapping[str, tuple[str, ...]]
    by_source: Mapping[str, tuple[str, ...]]
    decisions: Mapping[str, _RecordedDecision]
    review_heads: tuple[str, ...]


def _append_unique(items: dict[str, list[str]], key: str, value: str) -> None:
    bucket = items.setdefault(key, [])
    if value not in bucket:
        bucket.append(value)


def _load_ticket_index(connection: sqlite3.Connection, ticket: TrackedTicket) -> _TicketHeadIndex:
    by_handoff: dict[str, list[str]] = {}
    by_source: dict[str, list[str]] = {}
    review_heads: list[str] = []
    for row in connection.execute(
        """
        SELECT action, head, source_comment_id, handoff_comment_id
        FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND head IS NOT NULL
        ORDER BY created_at DESC, rowid DESC
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchall():
        head = str(row["head"])
        if not _is_full_sha(head):
            continue
        action = str(row["action"])
        if action == "review":
            if head not in review_heads:
                review_heads.append(head)
            if row["handoff_comment_id"]:
                _append_unique(by_handoff, str(row["handoff_comment_id"]), head)
        elif action in ("fix", "clarify", "capped") and row["source_comment_id"]:
            _append_unique(by_source, str(row["source_comment_id"]), head)
    decisions: dict[str, _RecordedDecision] = {}
    for row in connection.execute(
        """
        SELECT subject, head, outcome, finding_ids, current_blocking_count
        FROM engine_decisions
        WHERE lower(repo) = ? AND ticket_id = ? AND site IN ('cap', 'repeat')
        ORDER BY decided_at DESC, rowid DESC
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchall():
        subject = str(row["subject"])
        if subject in decisions:
            continue
        decisions[subject] = _RecordedDecision(
            head=str(row["head"]) if row["head"] else None,
            outcome=str(row["outcome"]),
            finding_ids=tuple(json.loads(row["finding_ids"] or "[]")),
            current_blocking_count=(
                int(row["current_blocking_count"])
                if row["current_blocking_count"] is not None
                else None
            ),
        )
    return _TicketHeadIndex(
        by_handoff={key: tuple(values) for key, values in by_handoff.items()},
        by_source={key: tuple(values) for key, values in by_source.items()},
        decisions=decisions,
        review_heads=tuple(review_heads),
    )


def _resolve_accepted_head(
    cid: str,
    recorded_head: str | None,
    header_head: str | None,
    index: _TicketHeadIndex,
    *,
    fallback: str | None = None,
) -> str | None:
    recorded = recorded_head or None
    header = header_head or None
    fallback_head = fallback or None
    reported = recorded or header
    if reported is not None and _is_full_sha(reported):
        return reported
    direct: list[str] = [
        *index.by_handoff.get(cid, ()),
        *index.by_source.get(cid, ()),
    ]
    decision = index.decisions.get(cid)
    if decision is not None and decision.head is not None and _is_full_sha(decision.head):
        direct.append(decision.head)
    if fallback_head is not None and _is_full_sha(fallback_head):
        direct.append(fallback_head)
    if reported is not None:
        for candidate in direct:
            if _matching_head(reported, candidate) is not None:
                return candidate
        if header is not None and _is_full_sha(header) and _matching_head(reported, header) is not None:
            return header
        matches = [candidate for candidate in index.review_heads if _matching_head(reported, candidate) is not None]
        if len(matches) == 1:
            return matches[0]
        return reported
    return direct[0] if direct else fallback_head


def _accepted_blocking_count(
    persisted_ids: frozenset[str] | None,
    qa_failed: frozenset[str],
    decision: _RecordedDecision | None,
    item: Comment | None,
    parsed: object | None,
) -> int | None:
    if persisted_ids is not None:
        return len(persisted_ids | qa_failed)
    if decision is not None and decision.current_blocking_count is not None:
        return decision.current_blocking_count
    if decision is not None and decision.outcome == "granted" and decision.finding_ids:
        return len(frozenset(decision.finding_ids) | qa_failed)
    if item is not None and parsed is not None:
        return len(verdict_blocking(item, qa_failed))
    if decision is not None and decision.finding_ids:
        return len(frozenset(decision.finding_ids) | qa_failed)
    if qa_failed:
        return len(qa_failed)
    return None


def _synthetic_order(cid: str, posted_at: float | None) -> tuple[float, int, int | str]:
    at = float(posted_at or 0.0)
    if cid.isascii() and cid.isdigit():
        return at, 0, int(cid)
    return at, 1, cid


def engine_marker(site: Site, subject: str) -> str:
    return f"<!-- orch-engine site={site} subject={subject} -->"


def auto_extra_marker(verdict_id: str) -> str:
    return f"<!-- orch-auto-extra verdict={verdict_id} -->"


def _valid_ids(texts: Iterable[str]) -> tuple[FindingId, ...]:
    valid = []
    for text in texts:
        try:
            valid.append(finding_id(text))
        except ValueError:
            continue
    return tuple(sorted(valid))


_NOTICE_OPENINGS: dict[Site, str] = {
    "cap": "Factory granted one more review round at the cap in code, because blocking findings {ids}",
    "repeat": "Factory resumed the paused fix in code at a first repeat stop, because finding {ids}",
}


def _notice(site: Site, ids: list[str], header: str, subject: str) -> str:
    return (
        f"{_NOTICE_OPENINGS[site].format(ids=', '.join(ids))} had no earlier extra round. It needs no action.\n\n"
        f"Validated header: `{header}`\n\n"
        f"{engine_marker(site, subject)}\n"
    )


def prior_grants(history: Iterable[StopRecord], verdict_id: str) -> frozenset[FindingId] | None:
    released = [record for record in history if record.released_by is not None and record.verdict_id != verdict_id]
    if not all(record.complete for record in released):
        return None
    return frozenset(_valid_ids(found for record in released for found in record.finding_ids))


@runtime_checkable
class ReviewPort(Protocol):
    def _stop_history(self, ticket: TrackedTicket) -> tuple[StopRecord, ...]: ...

    def _effective_cap(
        self,
        ticket: TrackedTicket,
        connection: sqlite3.Connection | None = None,
    ) -> int: ...

    def _apply_round_grant(
        self,
        ticket: TrackedTicket,
        grant: RoundGrant,
        *,
        trusted_review: bool = False,
    ) -> tuple[str, bool, bool] | None: ...

    def _after_lift(self, ticket: TrackedTicket, queued: bool, reopened: bool) -> None: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def _capped_stop(self, ticket: TrackedTicket, verdict: Comment) -> Literal["capped", "stalled"]: ...

    def _stop_disputed(self, ticket: TrackedTicket, verdict: Comment, stop: Stop) -> frozenset[str]: ...

    def _stop_question(
        self, ticket: TrackedTicket, verdict: Comment, stop: Stop, disputed: frozenset[str]
    ) -> str: ...

    def _project_wake_detail(
        self,
        ticket: TrackedTicket,
        detail: str,
        *,
        question: str | None = None,
    ) -> str: ...

    def wake_grok_once(
        self,
        ticket: TrackedTicket,
        *,
        reason: str,
        source_comment_id: str,
        detail: str,
        head: str | None = None,
        once_key: str | None = None,
    ) -> None: ...


class ReviewCoordinator:
    def __init__(self, *, queue: SQLiteJobQueue, connect: Callable[[], sqlite3.Connection], port: ReviewPort) -> None:
        self.queue = queue
        self.connect = connect
        self.port = port

    def wake_capped(self, ticket: TrackedTicket, comment: Comment) -> bool:
        stop = self.port._capped_stop(ticket, comment)
        if ticket.factory.rule_engine == "on" and self.on_cap(ticket, comment, stop):
            return True
        self.port.wake_grok_once(
            ticket,
            reason="capped",
            source_comment_id=comment.id,
            detail=self.port._project_wake_detail(
                ticket,
                f"{_CAPPED_DETAIL[stop]}, {_comment_link(comment)}",
                question=self.port._stop_question(
                    ticket, comment, stop, self.port._stop_disputed(ticket, comment, stop)
                ),
            ),
            head=ticket.current_head,
        )
        return False

    def auto_granted_cap_extra(
        self,
        ticket: TrackedTicket,
        state: sqlite3.Row,
        convergence: Continue | Stalled,
    ) -> int | None:
        return cap_grant(stop_policy(ticket.factory), convergence, int(state["cap_extra"]), bool(state["stuck"]))

    def record_auto_extra(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        granted: int,
        convergence: Continue | Stalled,
        *,
        round_number: int | None = None,
        cap: int | None = None,
    ) -> None:
        policy = stop_policy(ticket.factory)
        reason = grant_reason(policy, granted, convergence)
        body = f"{reason}\n\n{auto_extra_marker(comment.id)}"
        connection.execute(
            """
            INSERT OR IGNORE INTO auto_extra_comments (
                repo, ticket_id, comment_id, body, status, created_at
            ) VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment.id, body, self.queue.now()),
        )
        if (
            isinstance(policy, ConvergencePolicy)
            and isinstance(convergence, Continue)
            and round_number is not None
            and cap is not None
        ):
            snapshot = self._verdict_snapshot_on(connection, ticket, comment, round_number=round_number)
            ruling = convergence_cap_ruling(reduced=convergence.reduced, round=round_number, cap=cap)
            self.log_ruling(
                connection,
                ticket,
                "cap",
                comment.id,
                ruling,
                snapshot.finding_ids,
                meta=snapshot.meta,
                post_notice=False,
            )

    def drain_auto_extra(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT comment_id, body FROM auto_extra_comments
                WHERE repo = ? AND ticket_id = ? AND status = 'pending'
                ORDER BY created_at, comment_id
                """,
                key,
            ).fetchall()
        if not rows:
            return
        actions = self.port._review_actions(ticket)
        for row in rows:
            verdict_id = str(row["comment_id"])
            actions.comment_once(ticket, str(row["body"]), auto_extra_marker(verdict_id))
            with self.connect() as connection:
                connection.execute(
                    """
                    UPDATE auto_extra_comments SET status = 'posted'
                    WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                    """,
                    (*key, verdict_id),
                )
                connection.commit()

    def _verdict_snapshot_with_previous(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        verdict: Comment,
        *,
        round_number: int | None = None,
        current_blocking: Iterable[str] | None = None,
    ) -> tuple[VerdictSnapshot, str | None]:
        index = _load_ticket_index(connection, ticket)
        try:
            verdict_fields = parse_comment(verdict.body).as_dict()
        except HandoffError:
            verdict_fields = {}
        current_head_row = connection.execute(
            "SELECT head FROM verdict_heads WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
            (ticket.repo.lower(), ticket.ticket_id, verdict.id),
        ).fetchone()
        current_recorded_head = (
            str(current_head_row["head"])
            if current_head_row is not None and current_head_row["head"] is not None
            else None
        )
        head = _resolve_accepted_head(
            verdict.id,
            current_recorded_head,
            verdict_fields.get("head"),
            index,
            fallback=ticket.current_head,
        )
        current_round = round_number if round_number is not None else _round_number(verdict_fields.get("round"))
        if current_round is None:
            state_row = connection.execute(
                "SELECT review_round FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            current_round = int(state_row["review_round"]) if state_row is not None else 0
        if current_blocking is None:
            event_row = connection.execute(
                """
                SELECT qa_failed, finding_ids FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, verdict.id),
            ).fetchone()
            current_qa = (
                frozenset(json.loads(event_row["qa_failed"] or "[]"))
                if event_row is not None
                else frozenset()
            )
            if event_row is not None and event_row["finding_ids"] is not None:
                blocking = frozenset(json.loads(event_row["finding_ids"])) | current_qa
            else:
                blocking = verdict_blocking(verdict, current_qa)
        else:
            blocking = frozenset(current_blocking)
        marks = ",".join("?" * len(ACCEPTED_REVISE_OUTCOMES))
        rows = connection.execute(
            f"""
            SELECT re.comment_id, re.qa_failed, re.finding_ids,
                   vh.head AS recorded_head, vh.review_round AS recorded_round,
                   vh.posted_at AS recorded_posted_at
            FROM review_events re
            LEFT JOIN verdict_heads vh
              ON vh.repo = re.repo
             AND vh.ticket_id = re.ticket_id
             AND vh.comment_id = re.comment_id
            WHERE re.repo = ? AND re.ticket_id = ? AND re.comment_id != ?
              AND re.outcome IN ({marks})
            """,
            (ticket.repo.lower(), ticket.ticket_id, verdict.id, *ACCEPTED_REVISE_OUTCOMES),
        ).fetchall()
        comments_by_id = {item.id: item for item in ticket.comments}
        earlier: list[_EarlierVerdict] = []
        for row in rows:
            cid = str(row["comment_id"])
            qa_failed = frozenset(json.loads(row["qa_failed"] or "[]"))
            persisted_ids = (
                frozenset(json.loads(row["finding_ids"]))
                if row["finding_ids"] is not None
                else None
            )
            recorded_head = str(row["recorded_head"]) if row["recorded_head"] is not None else None
            recorded_round = int(row["recorded_round"]) if row["recorded_round"] is not None else None
            item = comments_by_id.get(cid)
            parsed = None
            if item is not None:
                try:
                    parsed = parse_comment(item.body)
                except HandoffError:
                    parsed = None
            item_fields = parsed.as_dict() if parsed is not None else {}
            entry_round = recorded_round if recorded_round is not None else _round_number(item_fields.get("round"))
            entry_head = _resolve_accepted_head(
                cid,
                recorded_head,
                item_fields.get("head") if parsed is not None else None,
                index,
            )
            blocking_count = _accepted_blocking_count(
                persisted_ids,
                qa_failed,
                index.decisions.get(cid),
                item,
                parsed,
            )
            order = _comment_order(item) if item is not None else _synthetic_order(cid, row["recorded_posted_at"])
            if entry_round is not None and entry_round < current_round:
                earlier.append(_EarlierVerdict(entry_round, order, entry_head, blocking_count))
        earlier.sort(key=lambda entry: (entry.round, entry.order), reverse=True)
        if not earlier:
            prior_blocking_count: int | None = None
            patch_state: PatchState = "first-round"
            previous_head: str | None = None
        else:
            previous = earlier[0]
            prior_blocking_count = previous.blocking_count
            previous_head = previous.head
            if head is not None and any(
                entry.head is not None and _matching_head(entry.head, head) is not None for entry in earlier
            ):
                patch_state = "same-head"
            else:
                patch_state = "changed"
        snapshot = VerdictSnapshot(
            meta=DecisionMeta(
                head=head,
                prior_blocking_count=prior_blocking_count,
                current_blocking_count=len(blocking),
            ),
            finding_ids=_valid_ids(blocking),
            patch_state=patch_state,
        )
        return snapshot, previous_head

    def _verdict_snapshot_on(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        verdict: Comment,
        *,
        round_number: int | None = None,
        current_blocking: Iterable[str] | None = None,
    ) -> VerdictSnapshot:
        return self._verdict_snapshot_with_previous(
            connection,
            ticket,
            verdict,
            round_number=round_number,
            current_blocking=current_blocking,
        )[0]

    def _same_patch(self, ticket: TrackedTicket, head: str | None, previous_head: str | None) -> bool:
        if head is None or previous_head is None:
            return False
        if not (_is_full_sha(head) and _is_full_sha(previous_head)):
            return False
        try:
            actions = self.port._review_actions(ticket)
            current_patch = actions.stable_patch_id(ticket, head)
            if not _is_patch_id(current_patch):
                return False
            previous_patch = actions.stable_patch_id(ticket, previous_head)
        except Exception:
            return False
        return _is_patch_id(previous_patch) and current_patch.lower() == previous_patch.lower()

    def verdict_snapshot(
        self,
        ticket: TrackedTicket,
        verdict: Comment,
        *,
        round_number: int | None = None,
        current_blocking: Iterable[str] | None = None,
        check_patch: bool = False,
    ) -> VerdictSnapshot:
        with self.connect() as connection:
            snapshot, previous_head = self._verdict_snapshot_with_previous(
                connection,
                ticket,
                verdict,
                round_number=round_number,
                current_blocking=current_blocking,
            )
        if (
            check_patch
            and snapshot.patch_state == "changed"
            and self._same_patch(ticket, snapshot.meta.head, previous_head)
        ):
            return replace(snapshot, patch_state="same-patch")
        return snapshot

    def _logged_cap(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, subject: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT outcome, notice_status FROM engine_decisions
            WHERE lower(repo) = ? AND ticket_id = ? AND site = 'cap' AND subject = ?
            """,
            (ticket.repo.lower(), ticket.ticket_id, subject),
        ).fetchone()

    def on_cap(self, ticket: TrackedTicket, verdict: Comment, stop: Literal["capped", "stalled"]) -> bool:
        try:
            subject = comment_id(verdict.id)
        except ValueError:
            return False
        with self.connect() as connection:
            logged = self._logged_cap(connection, ticket, subject)
        if logged is not None:
            if logged["outcome"] == "granted" and logged["notice_status"] != "void":
                self.apply_engine_grants(ticket)
                return True
            return False
        history = self.port._stop_history(ticket)
        named = next((record.finding_ids for record in history if record.verdict_id == verdict.id), frozenset())
        ids = _valid_ids(named)
        if len(ids) != len(named):
            ids = ()
        prior = prior_grants(history, verdict.id)
        snapshot = self.verdict_snapshot(ticket, verdict, current_blocking=named, check_patch=True)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            logged = self._logged_cap(connection, ticket, subject)
            if logged is None:
                state = connection.execute(
                    "SELECT review_round, stuck FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                    (ticket.repo.lower(), ticket.ticket_id),
                ).fetchone()
                round_number = int(state["review_round"])
                if answers_rebase_review(connection, ticket, round_number):
                    ruling = Ruling("first-cap-grant", Escalate("rebase-review"), ())
                    self.log_ruling(connection, ticket, "cap", subject, ruling, ids, meta=snapshot.meta)
                    granted = False
                else:
                    auto_prior = self._auto_extra_finding_ids(connection, ticket, verdict.id)
                    combined_prior = None if (prior is None or auto_prior is None) else prior | auto_prior
                    ruling = decide(
                        StopFacts(
                            site="cap",
                            stop=stop,
                            verdict_id=subject,
                            finding_ids=ids,
                            repeat_stops=0,
                            prior_grants=combined_prior,
                            round=round_number,
                            cap=self.port._effective_cap(ticket, connection),
                            stuck=bool(state["stuck"]),
                            policy=policy_name(stop_policy(ticket.factory)),
                            patch_state=snapshot.patch_state,
                        )
                    )
                    self.log_ruling(connection, ticket, "cap", subject, ruling, ids, meta=snapshot.meta)
                    granted = isinstance(ruling.outcome, Grant)
            else:
                granted = logged["outcome"] == "granted" and logged["notice_status"] != "void"
            connection.commit()
        if not granted:
            return False
        self.apply_engine_grants(ticket)
        return True

    def _auto_extra_finding_ids(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, verdict_id: str
    ) -> frozenset[FindingId] | None:
        rows = connection.execute(
            """
            SELECT aec.comment_id, re.finding_ids
            FROM auto_extra_comments aec
            LEFT JOIN review_events re
              ON re.repo = aec.repo
             AND re.ticket_id = aec.ticket_id
             AND re.comment_id = aec.comment_id
            WHERE aec.repo = ? AND aec.ticket_id = ? AND aec.comment_id != ?
            """,
            (ticket.repo.lower(), ticket.ticket_id, verdict_id),
        ).fetchall()
        if not rows:
            return frozenset()
        from lib.evidence.findings import blocking_ids

        bodies = {item.id: item.body for item in ticket.comments}
        found: list[str] = []
        for row in rows:
            cid = str(row["comment_id"])
            if row["finding_ids"] is not None:
                found.extend(json.loads(row["finding_ids"]))
                continue
            decision_row = connection.execute(
                """
                SELECT finding_ids FROM engine_decisions
                WHERE lower(repo) = ? AND ticket_id = ? AND site = 'cap'
                  AND outcome = 'granted' AND subject = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, cid),
            ).fetchone()
            if decision_row is not None and decision_row["finding_ids"] is not None:
                found.extend(json.loads(decision_row["finding_ids"]))
                continue
            body = bodies.get(cid)
            if body is None:
                return None
            try:
                parsed = parse_comment(body)
            except HandoffError:
                return None
            found.extend(blocking_ids(parsed.body))
        return frozenset(_valid_ids(found))

    def on_repeat(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        verdict: Comment,
        named: frozenset[str],
        stops: int,
        prior: frozenset[FindingId] | None,
        round_number: int,
        *,
        snapshot: VerdictSnapshot | None = None,
    ) -> bool:
        try:
            subject = comment_id(verdict.id)
        except ValueError:
            return False
        ids = _valid_ids(named)
        if len(ids) != len(named):
            ids = ()
        if snapshot is None:
            snapshot = self._verdict_snapshot_on(
                connection, ticket, verdict, round_number=round_number, current_blocking=named
            )
        state = connection.execute(
            "SELECT stuck FROM ticket_state WHERE repo = ? AND ticket_id = ?",
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchone()
        auto_prior = self._auto_extra_finding_ids(connection, ticket, verdict.id)
        combined_prior = None if (prior is None or auto_prior is None) else prior | auto_prior
        ruling = decide(
            StopFacts(
                site="repeat",
                stop="repeat",
                verdict_id=subject,
                finding_ids=ids,
                repeat_stops=stops,
                prior_grants=combined_prior,
                round=round_number,
                cap=self.port._effective_cap(ticket, connection),
                stuck=bool(state["stuck"]),
                policy=policy_name(stop_policy(ticket.factory)),
                patch_state=snapshot.patch_state,
            )
        )
        self.log_ruling(connection, ticket, "repeat", subject, ruling, ids, meta=snapshot.meta)
        return isinstance(ruling.outcome, Grant)

    def apply_engine_grants(self, ticket: TrackedTicket) -> None:
        with self.connect() as connection:
            pending = connection.execute(
                """
                SELECT site, subject, finding_ids, header FROM engine_decisions
                WHERE lower(repo) = ? AND ticket_id = ? AND site IN ('cap', 'repeat')
                  AND outcome = 'granted' AND notice_status = 'pending'
                ORDER BY decided_at, subject
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        for row in pending:
            site: Literal["cap", "repeat"] = row["site"]
            subject = str(row["subject"])
            if site == "cap":
                stop = next((item for item in ticket.comments if item.id == subject), None)
                if stop is None:
                    continue
                result = self.port._apply_round_grant(ticket, RoundGrant.engine(stop))
                if result is None or result[0] != "queued-fix":
                    self._mark_notice(ticket, site, subject, "void")
                    continue
            self.port._after_lift(ticket, queued=True, reopened=False)
            self.port._review_actions(ticket).comment_once(
                ticket,
                _notice(site, json.loads(row["finding_ids"]), str(row["header"]), subject),
                engine_marker(site, subject),
            )
            self._mark_notice(ticket, site, subject, "posted")

    def _mark_notice(
        self, ticket: TrackedTicket, site: Literal["cap", "repeat"], subject: str, status: Literal["void", "posted"]
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE engine_decisions SET notice_status = ?
                WHERE lower(repo) = ? AND ticket_id = ? AND site = ? AND subject = ?
                """,
                (status, ticket.repo.lower(), ticket.ticket_id, site, subject),
            )
            connection.commit()

    def log_ruling(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        site: Site,
        subject: str,
        ruling: Ruling,
        finding_ids: tuple[FindingId, ...],
        *,
        meta: DecisionMeta = DecisionMeta(),
        post_notice: bool = True,
    ) -> bool:
        outcome = OUTCOME_COLUMN[type(ruling.outcome)]
        reason = ruling.outcome.reason if isinstance(ruling.outcome, Escalate) else None
        header = ruling.outcome.header if isinstance(ruling.outcome, Grant) else None
        notice_status = "pending" if post_notice and isinstance(ruling.outcome, Grant) else None
        checks = json.dumps(
            [
                {"name": check.name, "passed": check.passed, "value": check.value}
                for check in ruling.checks
            ]
        )
        before = connection.total_changes
        connection.execute(
            """
            INSERT INTO engine_decisions (
                repo, ticket_id, site, subject, rule, outcome, reason, checks,
                finding_ids, header, decided_at, notice_status, head,
                prior_blocking_count, current_blocking_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (repo, ticket_id, site, subject) DO UPDATE SET
                rule = excluded.rule,
                outcome = excluded.outcome,
                reason = excluded.reason,
                checks = excluded.checks,
                finding_ids = excluded.finding_ids,
                header = excluded.header,
                decided_at = excluded.decided_at,
                notice_status = excluded.notice_status,
                head = excluded.head,
                prior_blocking_count = excluded.prior_blocking_count,
                current_blocking_count = excluded.current_blocking_count
            WHERE engine_decisions.outcome IS NOT excluded.outcome
                OR engine_decisions.reason IS NOT excluded.reason
                OR engine_decisions.header IS NOT excluded.header
            """,
            (
                ticket.repo,
                ticket.ticket_id,
                site,
                subject,
                ruling.rule,
                outcome,
                reason,
                checks,
                json.dumps(list(finding_ids)),
                header,
                self.queue.now(),
                notice_status,
                meta.head,
                meta.prior_blocking_count,
                meta.current_blocking_count,
            ),
        )
        written = connection.total_changes > before
        if written:
            line = (
                f"orch poll: engine {ticket.repo} {ticket.ticket_id} site={site}"
                f" subject={subject} rule={ruling.rule} outcome={outcome}"
            )
            print(line if reason is None else f"{line} reason={reason}", flush=True)
        return written
