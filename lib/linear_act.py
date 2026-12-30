from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from lib import heal, max_actions
from lib.dashboard_config import is_approver
from lib.handoff import HandoffError, parse_header_line
from lib.linear_upload import LinearClient, LinearError
from lib.max_actions import ACTIONS, WHYS, ActionName, CommentId, Why, public_comment_id
from lib.orch_yml import Approvals
from lib.settings_apply import (APPLIED, FAILED, REFUSED, AuditEntry, BadRequest, Deferred, _clip, _has_file,
                                _validate_envelope)
from lib.write_gate import recorded_refusal

KEYS = frozenset({"id", "actor", "requested_at", "target", "repo", "ticket_id", "action", "expect_state",
                  "expect_why", "expect_comment_id", "body"})
LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MAX_BODY = 65536


@dataclass(frozen=True)
class LinearActRequest:
    id: str
    actor: str
    requested_at: str
    repo: str
    ticket_id: str
    action: ActionName
    expect_state: str
    expect_why: Why
    expect_comment_id: CommentId | None
    body: str


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _approver_header(body: str) -> bool:
    try:
        found = parse_header_line(body.split("\n", 1)[0])
    except HandoffError:
        return False
    return found.get("from") == "approver" and found.get("role") == "approver"


def parse(data: dict, stem: str) -> LinearActRequest:
    if frozenset(data) != KEYS:
        raise BadRequest("bad-keys")
    _validate_envelope(data, stem)
    if not _matches(REPO, data["repo"]):
        raise BadRequest("bad-repo")
    if not _matches(LINEAR_KEY, data["ticket_id"]):
        raise BadRequest("bad-ticket_id")
    action = data["action"]
    spec = ACTIONS.get(action) if isinstance(action, str) else None
    if spec is None or spec.head_bound or spec.stop_bound:
        raise BadRequest("bad-action")
    state, why, comment_id = data["expect_state"], data["expect_why"], data["expect_comment_id"]
    if (not isinstance(state, str) or not state or not isinstance(why, str) or why not in WHYS
            or (comment_id is not None and public_comment_id(comment_id) is None)):
        raise BadRequest("bad-expect")
    body = data["body"]
    if not isinstance(body, str) or not body or len(body) > MAX_BODY:
        raise BadRequest("bad-body")
    if not _approver_header(body):
        raise BadRequest("bad-header")
    return LinearActRequest(
        id=data["id"], actor=data["actor"], requested_at=data["requested_at"], repo=data["repo"],
        ticket_id=data["ticket_id"], action=action, expect_state=state, expect_why=why,
        expect_comment_id=public_comment_id(comment_id), body=body,
    )


def _wait_refusal(request: LinearActRequest, found: max_actions.TicketWait | None) -> str | None:
    if found is None:
        return "not-tracked"
    if found.state != request.expect_state or found.wait is None or found.wait.why != request.expect_why:
        return "changed"
    if found.wait.comment_id != request.expect_comment_id:
        return "already-answered"
    if request.action not in found.actions:
        return "not-applicable"
    return None


def _refusal(request: LinearActRequest, db: Path) -> str | None:
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")
        if recorded_refusal(connection, request.repo, request.ticket_id) is not None:
            return "not-ours"
        context = max_actions.ticket_action_context(connection, request.repo, request.ticket_id)
        found = context.ticket_wait if context else max_actions.ticket_wait(connection, request.repo, request.ticket_id)
        if reason := _wait_refusal(request, found):
            return reason
        if context is None or context.channel != "pre-pr-linear":
            return "not-pre-pr-linear"
    return None


def _marker(request_id: str) -> str:
    return f"<!-- dashboard-act {request_id} -->"


def _post(linear: LinearClient, issue: str, request: LinearActRequest) -> str:
    return linear.comment(issue, request.body.rstrip("\n") + "\n\n" + _marker(request.id))


def _guarded_post(
    request: LinearActRequest, *, approver: str, approvals: Approvals | None, db: Path, receipt_dir: Path,
    linear: LinearClient, clock: Callable[[], float],
) -> tuple[str, str | None, str | None]:
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        context = max_actions.ticket_action_context(connection, request.repo, request.ticket_id)
    if context is None or context.channel != "pre-pr-linear" or _wait_refusal(request, context.ticket_wait):
        return REFUSED, "changed", None
    try:
        binding = max_actions.binding_for(context, request.action)
        max_actions.OperatorActionReceipt(binding, request.actor, request.id, int(clock()), "pending", None, None)
    except ValueError:
        return REFUSED, "bad-receipt-id", None

    issue = linear.issue_id(request.ticket_id)
    store = max_actions.PrivateReceiptStore(receipt_dir)
    attempted = False
    returned = False

    def lookup(receipt: max_actions.OperatorActionReceipt) -> str | None:
        return linear.find_comment(issue, _marker(receipt.request_id))

    report = max_actions.reconcile_receipt(
        binding, actor=request.actor, approver=approver, approvals=approvals, db=db, store=store, tracker_lookup=lookup,
    )
    if report.decision == "allow_submit":
        # A failed marker read must leave no pending receipt. The guard rechecks the wait under lock.
        found = linear.find_comment(issue, _marker(request.id))

        def transport(_pending: max_actions.OperatorActionReceipt) -> tuple[int, str]:
            nonlocal attempted, returned
            if found is not None:
                return 200, found
            attempted = True
            comment_id = _post(linear, issue, request)
            returned = True
            return 200, comment_id

        report = max_actions.submit_guarded_action(
            binding, actor=request.actor, request_id=request.id, approver=approver, approvals=approvals,
            db=db, store=store, transport=transport, clock=clock, tracker_lookup=lookup,
        )
    # A refusal in the settings audit would authorize another submission.
    if attempted and report.decision != "suppress_duplicate":
        return FAILED, "receipt-ambiguous" if returned else "linear-uncertain", None
    if report.decision == "refuse_stale_wait":
        return REFUSED, "changed", None
    if report.decision == "refuse_unauthorized":
        return REFUSED, "not-approver", None
    try:
        receipt = store.read(report.binding_key)
    except max_actions.ReceiptStoreError:
        if report.evidence == "receipt-store-error":
            return REFUSED, "receipt-ambiguous", None
        return FAILED, "receipt-ambiguous", None
    same_request = receipt is not None and receipt.request_id == request.id
    if report.decision == "suppress_duplicate":
        if same_request and report.comment_id:
            return APPLIED, None, report.comment_id
        if receipt and not same_request and not attempted:
            return REFUSED, "already-posted", report.comment_id
        return FAILED, "receipt-ambiguous", None
    if same_request:
        return FAILED, "receipt-ambiguous", None
    return REFUSED, "receipt-ambiguous", None


def apply(request: LinearActRequest, *, approver: str, db: Path | None, clock: Callable[[], float],
          linear: LinearClient | None = None, linear_configured: bool = False,
          approvals: Approvals | None = None, receipt_dir: Path | None = None) -> AuditEntry:
    new = None
    if receipt_dir is None and approvals is None:
        authorized = is_approver(request.actor, approver)
    else:
        authorized = max_actions.is_authorized_actor(request.actor, approver=approver, approvals=approvals)
    if not authorized:
        result, error = REFUSED, "not-approver"
    elif db is None or not _has_file(db):
        result, error = REFUSED, "no-orch-db"
    else:
        try:
            if reason := _refusal(request, db):
                result, error = REFUSED, reason
            elif linear is None and linear_configured:
                raise Deferred("linear-act (no-linear-key)")
            elif linear is None:
                result, error = FAILED, "no-linear-key"
            elif receipt_dir is None:
                issue = linear.issue_id(request.ticket_id)
                new = linear.find_comment(issue, _marker(request.id))
                if new is None:
                    new = _post(linear, issue, request)
                result, error = APPLIED, None
            else:
                result, error, new = _guarded_post(
                    request, approver=approver, approvals=approvals, db=db, receipt_dir=receipt_dir,
                    linear=linear, clock=clock,
                )
        except sqlite3.Error:
            result, error = FAILED, "orch-db"
        except LinearError as exc:
            result, error = FAILED, str(exc)
    return AuditEntry(
        id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
        applied_at=heal.stamp(clock()), device=None, field=request.action, previous=request.expect_state,
        new=new, result=result, error=error, target="linear-act",
    )
