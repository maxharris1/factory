"""Plan-step handling (T_plan)."""

from __future__ import annotations

import posixpath
import re
import sqlite3
import sys
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from lib.dispatch.helpers import (
    _comment_link,
    _planner_harness,
    _round_number,
    _scope,
    _stored_plan_mode,
    plan_mode_of as plan_mode_of,
    plan_slot_for as plan_slot_for,
)
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import (
    AlreadyMergedShip,
    Comment,
    RetryableStateError,
    ReviewActions,
    TrackedTicket,
)
from lib.factory_md import effective_estimate, padded_estimate, padding_text
from lib.feeder_gates import FILE_PATH, matches_at_or_under
from lib.followups import (
    SplitPart,
    proposed_split,
    split_comment,
    split_dependencies,
    split_issue,
    split_journeys,
    split_link_marker,
    split_marker,
    split_parts,
)
from lib.handoff import HandoffError, parse_comment, plan_deletions, plan_estimate
from lib.journeys import Journey, QaCheck, QaPlan, qa_plan
from lib.queue import STOPPED_BY_APPROVER, Job, JobRequest, SQLiteJobQueue

if TYPE_CHECKING:
    from lib.feeder.template import IntakeTemplate


def _split_issue_number(ticket: TrackedTicket) -> str:
    return (ticket.source_issue or ticket.ticket_id).removeprefix("#")


_URL = re.compile(r"https?://\S+")
_PATH_TOKEN = re.compile(r"[\w.@*?/+~-]+")
_LOW_RISK_ROOTS = ("tests", "docs")


def _is_path(token: str) -> bool:
    bare = token.rstrip(".?")
    return bool(
        "/" in token
        or re.search(r"[*?]", bare)
        or FILE_PATH.fullmatch(bare)
        or re.match(r"\.[A-Za-z]", token)
    )


def _named_paths(text: str) -> list[str]:
    return [token for token in _PATH_TOKEN.findall(_URL.sub(" ", text)) if _is_path(token)]


def _low_risk_path(path: str, hold_paths: Collection[str]) -> bool:
    if ".." in path:
        return False
    path = posixpath.normpath(path.rstrip("."))
    if path.split("/", 1)[0] not in _LOW_RISK_ROOTS:
        return False
    wildcard = re.search(r"[*?]", path)
    if wildcard:
        path = path[: path.rindex("/", 0, wildcard.start())]
    return not matches_at_or_under(hold_paths, f"{path}/")


def _split_child_risk(parent_risk: str, part: SplitPart, hold_paths: Collection[str]) -> str:
    if part.risk == "high":
        return "high"
    if parent_risk == "low":
        return "low"
    paths = _named_paths(" ".join((part.title, *part.criteria)))
    if parent_risk == "high" and paths and all(_low_risk_path(path, hold_paths) for path in paths):
        return "low"
    return "high"


def _child_risk(ticket: TrackedTicket, part: SplitPart) -> str:
    hold = ticket.factory.hold
    return _split_child_risk(ticket.risk, part, hold.paths if hold is not None else ())


def _parent_journeys(ticket: TrackedTicket) -> tuple[Journey, ...]:
    from lib.feeder import parse_intake

    return parse_intake(ticket.issue_body or "", ()).journeys


_ABBREV = re.compile(r"\b(?:e\.g|i\.e)\.$", re.IGNORECASE)
_END_PUNCT = re.compile(r"[\w`\"'\u201d\u2019)\]][.!?]$")
_INLINE_HTML_SPAN = re.compile(r"<(code|kbd|samp|q)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_NEWLINE = re.compile(r"\r\n?|\n")
_QUOTE_CLOSE = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019"}
_BRACKET_CLOSE = {"(": ")", "[": "]"}


def _run_end(text: str, pos: int, ch: str) -> int:
    n = len(text)
    while pos < n and text[pos] == ch:
        pos += 1
    return pos


def _find_code_end(text: str, start: int) -> int | None:
    tick_end = _run_end(text, start, "`")
    width = tick_end - start
    j = tick_end
    n = len(text)
    while j < n:
        if text[j] == "`":
            end = _run_end(text, j, "`")
            if end - j == width:
                return end
            j = end
        else:
            j += 1
    return None


def _can_open_quote(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch in ("\u201c", "\u2018"):
        return True
    prev = text[pos - 1] if pos > 0 else ""
    if ch == "'":
        return not (prev.isalnum() or prev == "_")
    return not prev.isalnum() or (pos + 1 < len(text) and text[pos + 1].isalnum())


def _find_quote_end(text: str, start: int) -> int | None:
    if not _can_open_quote(text, start):
        return None
    closer = _QUOTE_CLOSE[text[start]]
    n = len(text)
    j = start + 1
    while j < n:
        if text[j] == "\\" and closer in ('"', "'"):
            j += 2
            continue
        if text[j] == closer:
            if (
                closer in ("'", "\u2019")
                and j > start + 1
                and text[j - 1].isalnum()
                and j + 1 < n
                and text[j + 1].isalnum()
            ):
                j += 1
                continue
            return j + 1
        j += 1
    return None


def _next_literal_span(text: str, pos: int) -> tuple[int, bool] | None:
    ch = text[pos]
    if ch == "`":
        end = _find_code_end(text, pos)
        return (end if end is not None else _run_end(text, pos, "`")), False
    if ch == "<":
        match = _INLINE_HTML_SPAN.match(text, pos)
        if match is not None:
            return match.end(), False
    if ch in _QUOTE_CLOSE:
        end = _find_quote_end(text, pos)
        if end is not None:
            return end, True
    return None


def _find_bracket_end(text: str, start: int) -> int | None:
    opener = text[start]
    closer = _BRACKET_CLOSE[opener]
    n = len(text)
    depth = 1
    j = start + 1
    while j < n:
        span = _next_literal_span(text, j)
        if span is not None:
            j = span[0]
            continue
        if text[j] == opener:
            depth += 1
        elif text[j] == closer:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _find_emphasis_end(text: str, start: int) -> tuple[int, int] | None:
    ch = text[start]
    n = len(text)
    open_end = _run_end(text, start, ch)
    width = open_end - start
    if open_end >= n or text[open_end].isspace():
        return None
    if start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        return None
    j = open_end
    while j < n:
        span = _next_literal_span(text, j)
        if span is not None:
            j = span[0]
            continue
        if text[j] == ch:
            close_end = _run_end(text, j, ch)
            if (
                close_end - j == width
                and not text[j - 1].isspace()
                and not (close_end < n and (text[close_end].isalnum() or text[close_end] == "_"))
            ):
                return close_end, width
            j = close_end
            continue
        j += 1
    return None


def _normalize_inline(text: str) -> str:
    n = len(text)
    parts: list[str] = []
    pending_space = False
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            pending_space = True
            i += 1
            continue
        if pending_space and parts:
            parts.append(" ")
        pending_space = False
        span = _next_literal_span(text, i)
        if span is not None:
            parts.append(_NEWLINE.sub(" ", text[i : span[0]]))
            i = span[0]
            continue
        parts.append(ch.casefold())
        i += 1
    return "".join(parts)


def _ends_enclosed_sentence(inner: str, text: str, pos: int) -> bool:
    if _END_PUNCT.search(inner) is None or _ABBREV.search(inner) is not None:
        return False
    n = len(text)
    if pos >= n or not text[pos].isspace():
        return False
    while pos < n and text[pos].isspace():
        pos += 1
    return pos < n and text[pos].isupper()


def _sentences(text: str) -> tuple[str, ...]:
    n = len(text)
    sentences: list[str] = []
    parts: list[str] = []
    pending_space = False

    def flush() -> None:
        nonlocal pending_space
        if parts:
            sentences.append("".join(parts).removesuffix("."))
            parts.clear()
        pending_space = False

    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            pending_space = True
            i += 1
            continue
        if pending_space and parts:
            parts.append(" ")
        pending_space = False
        span = _next_literal_span(text, i)
        if span is not None:
            end, is_quote = span
            chunk = _NEWLINE.sub(" ", text[i:end])
            parts.append(chunk)
            i = end
            if is_quote and _ends_enclosed_sentence(chunk[1:-1], text, i):
                flush()
            continue
        if ch in _BRACKET_CLOSE and (end := _find_bracket_end(text, i)) is not None:
            parts.append(_normalize_inline(text[i:end]))
            inner = text[i + 1 : end - 1]
            i = end
            if _ends_enclosed_sentence(inner, text, i):
                flush()
            continue
        if ch in ("*", "_"):
            found = _find_emphasis_end(text, i)
            if found is not None:
                end, width = found
                parts.append(_normalize_inline(text[i:end]))
                inner = text[i + width : end - width]
                i = end
                if _ends_enclosed_sentence(inner, text, i):
                    flush()
                continue
            end = _run_end(text, i, ch)
            parts.append(text[i:end])
            i = end
            continue
        parts.append(ch.casefold())
        i += 1
        if ch in ".!?" and i < n and text[i].isspace() and _ABBREV.search("".join(parts)) is None:
            flush()
    flush()
    return tuple(sentences)


def _matches_check(check_text: str, criterion_text: str) -> bool:
    needle = _sentences(check_text)
    haystack = _sentences(criterion_text)
    if not needle:
        return not haystack
    width = len(needle)
    return any(haystack[i : i + width] == needle for i in range(len(haystack) - width + 1))


def _child_qa_plan(parent: QaPlan, child: IntakeTemplate, body: str) -> QaPlan | None:
    from lib.evidence.criteria import numbered

    if not child.journeys:
        return None
    criteria = ((criterion.id, criterion.text) for criterion in numbered(body))
    emitted = qa_plan(parent.verify, parent.base_sha, child.journeys, criteria)
    return QaPlan.parse("\n".join(emitted.render()))


def _child_owns(child: QaPlan | None, check_text: str, journey: str) -> bool:
    if child is None:
        return False
    features = {item.id for item in child.journeys}
    if journey not in features:
        return False
    return any(
        journey in emitted.journeys and _matches_check(check_text, emitted.text)
        for emitted in child.checks
    )


def _unowned(plan: QaPlan, children: Collection[QaPlan | None]) -> tuple[QaCheck, str] | None:
    for check in plan.checks:
        for journey in check.journeys:
            if not any(_child_owns(child, check.text, journey) for child in children):
                return check, journey
    return None


def _intake_split(
    ticket: TrackedTicket,
    plan_text: str,
    *,
    comment_id: str = "",
    plan_url: str = "",
) -> tuple[SplitPart, ...]:
    from lib.feeder import parse_intake

    parts = split_parts(plan_text)
    if not parts:
        return ()
    journeys = split_journeys(parts, _parent_journeys(ticket))
    children: list[tuple[IntakeTemplate, str]] = []
    for number, part in enumerate(parts, 1):
        _, body = split_issue(
            _split_issue_number(ticket),
            plan_url,
            comment_id,
            number,
            part,
            _child_risk(ticket, part),
            (),
            journeys[number - 1],
        )
        child = parse_intake(body, (ticket.intake_label,))
        if child.defects:
            codes = ", ".join(defect.code for defect in child.defects)
            reasons = "; ".join(defect.reason for defect in child.defects)
        elif child.criteria != part.criteria:
            codes = "criteria-mismatch"
            reasons = f"expected {len(part.criteria)} criteria, intake read {len(child.criteria)}"
        else:
            children.append((child, body))
            continue
        print(
            f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split part {number} rejected: {codes}: {reasons}",
            file=sys.stderr,
            flush=True,
        )
        return ()
    parent_qa = QaPlan.parse(ticket.brief_comment.body) if ticket.brief_comment is not None else None
    if parent_qa is not None:
        child_plans = [_child_qa_plan(parent_qa, child, body) for child, body in children]
        if (missing := _unowned(parent_qa, child_plans)) is not None:
            check, journey = missing
            print(
                f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split rejected: "
                f"qa-unowned: {check.ac} [{journey}]: {check.text}",
                file=sys.stderr,
                flush=True,
            )
            return ()
    return parts


@dataclass(frozen=True)
class _PendingSplit:
    comment_id: str
    plan_text: str
    since: float
    closing: bool = False


@runtime_checkable
class PlanPort(Protocol):
    def _effective_cap(
        self,
        ticket: TrackedTicket,
        connection: sqlite3.Connection | None = None,
    ) -> int: ...

    def _enqueue_step(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        request: JobRequest,
        *,
        dedupe_key: str,
    ) -> tuple[Job, Comment | None]: ...

    def _ensure_stuck_wake_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        repo: str,
        ticket_id: str,
        detail: str | None,
    ) -> None: ...

    def _fail_abandoned_queued(self, connection: sqlite3.Connection) -> list[Job]: ...

    def _grok_request(self, request: JobRequest) -> JobRequest: ...

    def _handled_outcome(self, ticket: TrackedTicket, comment_id: str) -> str | None: ...

    def _job_detail(
        self,
        ticket: TrackedTicket,
        *,
        action: str,
        round_number: int | None = None,
        instruction: str | None = None,
        plan_text: str | None = None,
        cap: int | None = None,
        plan_round: int | None = None,
        plan_mode: str | None = None,
        unmapped: str | None = None,
    ) -> str: ...

    def _log_abandoned_jobs(self, closed: list[Job]) -> None: ...

    def _project_wake_detail(
        self,
        ticket: TrackedTicket,
        detail: str,
        *,
        question: str | None = None,
    ) -> str: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def _set_workflow_state(
        self,
        ticket: TrackedTicket,
        state: str,
    ) -> None: ...

    def _trusted(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        expected_bot: str,
        *,
        role: str,
    ) -> bool: ...

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None: ...

    def record_poll_error(
        self,
        repo: str,
        ticket_id: str,
        error: str | BaseException,
        detail: str | None = None,
        *,
        prefix: str = "",
    ) -> None: ...


class PlanCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        log: Callable[[str], None] | None,
        port: PlanPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.log = log
        self.port = port

    def record(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        plan_step = self.latest_step(ticket)
        if plan_step is None:
            return True, "rejected-plan-without-plan-job"
        builder_harness, generation = plan_step
        if not self.port._trusted(
            ticket,
            comment,
            fields,
            f"{builder_harness}-bot",
            role="builder",
        ):
            return True, "rejected-plan-author"
        ac = fields.get("ac")
        if ac not in ("met", "unmet"):
            return True, "rejected-plan-result"
        reported_round = _round_number(fields.get("round"))
        settled = self._open_plan_check(ticket, comment, reported_round)
        if settled in ("stale-plan", "auto-split"):
            return True, settled
        if settled == "waiting-max-size":
            self.port._write_state_label(ticket, "waiting-max")
            return True, settled
        if settled is not None:
            self.port._set_workflow_state(ticket, "plan-check")
            self.port._set_workflow_state(
                ticket,
                "stuck" if settled == "stuck-plan-gaps" else (
                    "planning" if settled == "queued-plan-gap" else "building"
                ),
            )
            return True, settled
        plan_text = parse_comment(comment.body).body.strip()
        estimate = plan_estimate(plan_text)
        mapped = ac == "met" and estimate is not None
        over_size = self._plan_over_size(ticket, estimate, plan_deletions(plan_text)) if mapped else None
        parts = (
            self._auto_split_parts(
                ticket,
                plan_text,
                comment_id=comment.id,
                plan_url=_comment_link(comment),
            )
            if mapped and over_size is not None
            else ()
        )
        self.port._write_state_label(ticket, "plan-check")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                """
                SELECT workflow_state, plan_gap_count, plan_check_comment_id,
                    review_round
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if (
                state is None
                or state["workflow_state"] != "plan-check"
                or state["plan_check_comment_id"] != comment.id
                or reported_round != int(state["plan_gap_count"]) + 1
            ):
                connection.commit()
                return True, "stale-plan"
            if parts:
                connection.execute(
                    """
                    UPDATE ticket_state SET paused_plan_text = ?, plan_estimate = ?
                    WHERE repo = ? AND ticket_id = ?
                    """,
                    (plan_text, estimate, ticket.repo.lower(), ticket.ticket_id),
                )
                connection.execute(
                    """
                    INSERT INTO plan_events (
                        repo, ticket_id, comment_id, outcome
                    ) VALUES (?, ?, ?, 'auto-split')
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, comment.id),
                )
                connection.commit()
                return True, "auto-split"
            gap_count = int(state["plan_gap_count"])
            paused: dict[str, object] = {}
            if mapped and over_size is not None:
                next_state = "waiting-max"
                outcome = "waiting-max-size"
                paused = {
                    "paused_action": "build",
                    "paused_recipient": ticket.factory.builder_harness,
                    "paused_head": None,
                    "paused_generation": generation,
                    "paused_question_id": comment.id,
                    "paused_plan_text": plan_text,
                }
                self._enqueue_plan_size_wake(
                    connection,
                    ticket,
                    comment_id=comment.id,
                    plan_url=_comment_link(comment),
                    plan_text=plan_text,
                    generation=generation,
                    over_size=over_size,
                )
            elif mapped:
                next_state = "building"
                outcome = "queued-plan-build"
                request = JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="build",
                    recipient=ticket.factory.builder_harness,
                    source_comment_id=comment.id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=generation,
                    detail=self.port._job_detail(
                        ticket,
                        action="build",
                        round_number=int(state["review_round"]) + 1,
                        cap=self.port._effective_cap(ticket, connection),
                        instruction=_comment_link(comment),
                        plan_text=plan_text,
                    ),
                )
                self.port._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    request,
                    dedupe_key=(
                        f"plan-build:{_scope(ticket.repo, ticket.ticket_id)}:"
                        f"{comment.id}"
                    ),
                )
            elif gap_count == 0:
                next_state = "planning"
                outcome = "queued-plan-gap"
                gap_count = 1
                prior_plan = connection.execute(
                    """
                    SELECT detail FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND action = 'plan'
                      AND attempt = 1
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                ).fetchone()
                prior_mode = _stored_plan_mode(
                    None if prior_plan is None else prior_plan["detail"]
                )
                self.port._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="plan",
                        recipient=_planner_harness(ticket),
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=generation,
                        detail=self.port._job_detail(
                            ticket,
                            action="plan",
                            instruction=(
                                "round=2/2; previous plan "
                                f"{_comment_link(comment)}"
                            ),
                            plan_round=2,
                            plan_mode=prior_mode,
                            plan_text=plan_text,
                            unmapped=_unmapped(fields, plan_text),
                        ),
                    ),
                    dedupe_key=(
                        f"plan-gap:{_scope(ticket.repo, ticket.ticket_id)}:"
                        f"{comment.id}"
                    ),
                )
            else:
                next_state = "stuck"
                outcome = "stuck-plan-gaps"
                gap_count = 2
                connection.execute(
                    """
                    UPDATE ticket_state
                    SET stuck = 1, stuck_reason = 'plan-gaps-2',
                        stuck_source_comment_id = ?, timeout_seconds = ?
                    WHERE repo = ? AND ticket_id = ?
                      AND NOT (stuck = 1 AND stuck_reason IS ?)
                    """,
                    (
                        comment.id,
                        ticket.job_timeout_minutes * 60,
                        ticket.repo.lower(),
                        ticket.ticket_id,
                        STOPPED_BY_APPROVER,
                    ),
                )
                self.port._ensure_stuck_wake_in_transaction(
                    connection,
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    detail=self.port._project_wake_detail(
                        ticket,
                        (
                            "plan has gaps a second time, "
                            f"{_comment_link(comment)}"
                        ),
                    ),
                )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                next_state,
                source="plan-gap",
                at=self.queue.now(),
                also={
                    "plan_gap_count": gap_count,
                    "plan_check_comment_id": None,
                    **paused,
                    **({"plan_estimate": estimate} if mapped else {}),
                },
            )
            connection.execute(
                """
                INSERT INTO plan_events (
                    repo, ticket_id, comment_id, outcome
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    comment.id,
                    outcome,
                ),
            )
            connection.commit()
        self.port._write_state_label(ticket, next_state)
        return True, outcome

    def _enqueue_plan_size_wake(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        *,
        comment_id: str,
        plan_url: str,
        plan_text: str,
        generation: int,
        over_size: str,
    ) -> None:
        self.queue.enqueue_in_transaction(
            connection,
            self.port._grok_request(
                JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="clarify",
                    recipient="grok",
                    source_comment_id=comment_id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=generation,
                    detail=self.port._project_wake_detail(
                        ticket,
                        f"plan-over-size: {over_size}, {plan_url}\n"
                        f"{proposed_split(plan_text)}",
                    ),
                )
            ),
            dedupe_key=(
                f"plan-size:{_scope(ticket.repo, ticket.ticket_id)}:"
                f"{comment_id}"
            ),
        )

    def _auto_split_parts(
        self,
        ticket: TrackedTicket,
        plan_text: str,
        *,
        comment_id: str = "",
        plan_url: str = "",
    ) -> tuple[SplitPart, ...]:
        if ticket.factory.tickets != "github" or not ticket.intake_label:
            return ()
        return _intake_split(ticket, plan_text, comment_id=comment_id, plan_url=plan_url)

    def _pending_split(self, ticket: TrackedTicket) -> _PendingSplit | None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT state.plan_check_comment_id, state.paused_plan_text,
                       state.split_close_comment_id
                FROM ticket_state AS state
                JOIN plan_events AS event
                  ON event.repo = state.repo AND event.ticket_id = state.ticket_id
                 AND event.comment_id = state.plan_check_comment_id
                WHERE state.repo = ? AND state.ticket_id = ?
                  AND state.workflow_state = 'plan-check'
                  AND state.paused_plan_text IS NOT NULL
                  AND event.outcome = 'auto-split'
                """,
                key,
            ).fetchone()
            if row is None:
                return None
            since = connection.execute(
                """
                SELECT max(at) FROM ticket_transitions
                WHERE repo = ? AND ticket_id = ? AND to_state = 'plan-check'
                """,
                key,
            ).fetchone()[0]
        comment_id = str(row["plan_check_comment_id"])
        return _PendingSplit(
            comment_id,
            str(row["paused_plan_text"]),
            float(since or 0.0),
            closing=row["split_close_comment_id"] == comment_id,
        )

    def _park_rejected_split(
        self,
        ticket: TrackedTicket,
        pending: _PendingSplit,
        plan_url: str,
    ) -> None:
        estimate = plan_estimate(pending.plan_text)
        over_size = (
            self._plan_over_size(ticket, estimate, plan_deletions(pending.plan_text))
            if estimate is not None
            else None
        )
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                """
                SELECT generation FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                  AND workflow_state = 'plan-check' AND plan_check_comment_id = ?
                """,
                (*key, pending.comment_id),
            ).fetchone()
            if state is None:
                connection.rollback()
                return
            generation = int(state["generation"])
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "waiting-max",
                source="plan-split-rejected",
                at=self.queue.now(),
                guard="workflow_state = 'plan-check' AND plan_check_comment_id = ?",
                guard_args=(pending.comment_id,),
                also={
                    "plan_check_comment_id": None,
                    "split_close_comment_id": None,
                    "paused_action": "build",
                    "paused_recipient": ticket.factory.builder_harness,
                    "paused_head": None,
                    "paused_generation": generation,
                    "paused_question_id": pending.comment_id,
                    "paused_plan_text": pending.plan_text,
                },
            )
            if not written:
                connection.rollback()
                return
            self._enqueue_plan_size_wake(
                connection,
                ticket,
                comment_id=pending.comment_id,
                plan_url=plan_url,
                plan_text=pending.plan_text,
                generation=generation,
                over_size=over_size or "auto-split rejected",
            )
            connection.execute(
                """
                UPDATE plan_events SET outcome = 'waiting-max-size'
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (*key, pending.comment_id),
            )
            connection.execute(
                """
                UPDATE handled_comments SET outcome = 'waiting-max-size'
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND outcome = 'auto-split'
                """,
                (*key, pending.comment_id),
            )
            connection.commit()
        try:
            self.port._write_state_label(ticket, "waiting-max")
        except RetryableStateError:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, "waiting-max-label")

    def finish_auto_split(self, ticket: TrackedTicket) -> None:
        pending = self._pending_split(ticket)
        if pending is None:
            return
        comment_id = pending.comment_id
        actions = self.port._review_actions(ticket)
        if not pending.closing:
            plan_url = next(
                (
                    _comment_link(comment)
                    for comment in ticket.comments
                    if comment.id == comment_id
                ),
                f"comment:{comment_id}",
            )
            parts = self._auto_split_parts(
                ticket,
                pending.plan_text,
                comment_id=comment_id,
                plan_url=plan_url,
            )
            if not parts:
                self._park_rejected_split(ticket, pending, plan_url)
                return
            issue = _split_issue_number(ticket)
            numbers: list[int] = []
            journeys = split_journeys(parts, _parent_journeys(ticket))
            for number, (part, depends) in enumerate(zip(parts, split_dependencies(parts)), 1):
                title, body = split_issue(
                    issue,
                    plan_url,
                    comment_id,
                    number,
                    part,
                    _child_risk(ticket, part),
                    tuple(numbers[ref - 1] for ref in depends),
                    journeys[number - 1],
                )
                numbers.append(
                    actions.file_issue(
                        ticket,
                        title,
                        body,
                        (ticket.intake_label,),
                        split_marker(comment_id, number),
                        pending.since,
                    )
                )
            actions.comment_once(
                ticket,
                split_comment(comment_id, tuple(numbers)),
                split_link_marker(comment_id),
            )
            self._mark_split_closing(ticket, comment_id)
        try:
            actions.close_pull(ticket)
        except AlreadyMergedShip:
            if self.log is not None:
                self.log(f"auto-split: {ticket.repo}#{ticket.ticket_id} merged before its PR closed; left open")
            return
        self._abandon_split(ticket, comment_id)

    def _mark_split_closing(self, ticket: TrackedTicket, comment_id: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE ticket_state SET split_close_comment_id = ?
                WHERE repo = ? AND ticket_id = ?
                  AND workflow_state = 'plan-check' AND plan_check_comment_id = ?
                """,
                (comment_id, ticket.repo.lower(), ticket.ticket_id, comment_id),
            )
            connection.commit()

    def closing_split(self, ticket: TrackedTicket) -> bool:
        """True when this split filed every child, posted its link, and sent
        the parent PR's close, so a closed PR is the split's own close."""
        pending = self._pending_split(ticket)
        return pending is not None and pending.closing

    def _abandon_split(self, ticket: TrackedTicket, comment_id: str) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "abandoned",
                source="plan-auto-split",
                at=self.queue.now(),
                guard="workflow_state = 'plan-check' AND plan_check_comment_id = ?",
                guard_args=(comment_id,),
                also={
                    "plan_check_comment_id": None,
                    "paused_plan_text": None,
                    "split_close_comment_id": None,
                },
            )
            if not written:
                connection.rollback()
                return
            closed = self.port._fail_abandoned_queued(connection)
            connection.commit()
        self.port._log_abandoned_jobs(closed)
        if self.log is not None:
            self.log(f"abandoned: {ticket.repo}#{ticket.ticket_id} split into intake issues")
        try:
            self.port._write_state_label(ticket, "abandoned")
        except RetryableStateError:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, "abandoned-label")

    def _plan_over_size(
        self, ticket: TrackedTicket, estimate: int, deletions: int | None
    ) -> str | None:
        """Why the plan is over the line, or None when it is not."""
        from lib.evidence.criteria import criteria_evidence

        criteria = len(
            criteria_evidence(
                issue_key=ticket.source_issue or ticket.ticket_id,
                issue_url=ticket.ticket_url,
                brief=ticket.brief_comment,
                issue_body=ticket.issue_body,
                pr_body=ticket.pr_body,
                ready_starts_review=ticket.ready_starts_review,
                pr_url=ticket.ticket_url,
                limit=sys.maxsize,
            ).criteria
        )
        max_lines = ticket.factory.plan_max_lines
        max_criteria = ticket.factory.plan_max_criteria
        factor = ticket.factory.plan_padding_factor
        effective = effective_estimate(estimate, deletions)
        padded = padded_estimate(effective, factor)
        if padded <= max_lines and criteria <= max_criteria:
            return None
        weighed = f" deletions={deletions} effective={effective}" if effective != estimate else ""
        return (
            f"estimate={estimate}{weighed} x{padding_text(factor)}={padded} (line {max_lines}), "
            f"criteria={criteria} (line {max_criteria})"
        )

    def _open_plan_check(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_round: int | None,
    ) -> str | None:
        """Move the ticket to plan-check for this plan comment, in one
        transaction. Returns the outcome when the comment is already settled
        (a replay, or stale-plan), None when the plan check is open."""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                """
                SELECT outcome FROM plan_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchone()
            if prior is not None:
                connection.commit()
                return str(prior["outcome"])
            state = connection.execute(
                """
                SELECT workflow_state, plan_gap_count, plan_check_comment_id
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            resuming = (
                state is not None
                and state["workflow_state"] == "plan-check"
                and state["plan_check_comment_id"] == comment.id
            )
            if (
                state is None
                or (state["workflow_state"] != "planning" and not resuming)
                or reported_round != int(state["plan_gap_count"]) + 1
            ):
                connection.commit()
                return "stale-plan"
            if not resuming:
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "plan-check",
                    source="plan-check",
                    at=self.queue.now(),
                    also={"plan_check_comment_id": comment.id},
                )
            connection.commit()
        return None

    def accepted_or_accepts(
        self, ticket: TrackedTicket, comment: Comment, reported_round: int | None
    ) -> bool:
        with self.connect() as connection:
            if connection.execute(
                """
                SELECT 1 FROM plan_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchone() is not None:
                return True
            state = connection.execute(
                """
                SELECT workflow_state, plan_gap_count, plan_check_comment_id
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return (
            self.port._handled_outcome(ticket, comment.id) is None
            and state is not None
            and (
                state["workflow_state"] == "planning"
                or (
                    state["workflow_state"] == "plan-check"
                    and state["plan_check_comment_id"] == comment.id
                )
            )
            and reported_round == int(state["plan_gap_count"]) + 1
        )

    def latest_step(self, ticket: TrackedTicket) -> tuple[str, int] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT recipient, generation FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'plan'
                  AND attempt = 1
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None:
            return None
        return str(row["recipient"]), int(row["generation"])


def gap_of(comment: Comment) -> tuple[str, str] | None:
    """A plan comment's text and the item it left unmapped, or None when the
    comment is not a plan."""
    try:
        handoff = parse_comment(comment.body)
    except HandoffError:
        return None
    fields = handoff.as_dict()
    if fields["kind"] != "plan":
        return None
    return handoff.body.strip(), _unmapped(fields, handoff.body)


def _unmapped(fields: Mapping[str, str], body: str) -> str:
    if "unsat" in fields:
        return fields["unsat"]
    return "expected size" if plan_estimate(body) is None else "not named"
