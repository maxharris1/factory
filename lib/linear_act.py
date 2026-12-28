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


def _refusal(request: LinearActRequest, db: Path) -> str | None:
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        found = max_actions.ticket_wait(connection, request.repo, request.ticket_id)
        foreign = recorded_refusal(connection, request.repo, request.ticket_id)
    if foreign is not None:
        return "not-ours"
    if found is None:
        return "not-tracked"
    if found.state != request.expect_state or found.wait is None or found.wait.why != request.expect_why:
        return "changed"
    if found.wait.comment_id != request.expect_comment_id:
        return "already-answered"
    if request.action not in found.actions:
        return "not-applicable"
    return None


def _post(request: LinearActRequest, linear: LinearClient) -> str:
    issue = linear.issue_id(request.ticket_id)
    marker = f"<!-- dashboard-act {request.id} -->"
    found = linear.find_comment(issue, marker)
    return found if found is not None else linear.comment(issue, request.body.rstrip("\n") + "\n\n" + marker)


def apply(request: LinearActRequest, *, approver: str, db: Path | None, clock: Callable[[], float],
          linear: LinearClient | None = None, linear_configured: bool = False) -> AuditEntry:
    new = None
    if not is_approver(request.actor, approver):
        result, error = REFUSED, "not-approver"
    elif db is None or not _has_file(db):
        result, error = REFUSED, "no-orch-db"
    else:
        try:
            reason = _refusal(request, db)
        except sqlite3.Error:
            result, error = FAILED, "orch-db"
        else:
            if reason:
                result, error = REFUSED, reason
            elif linear is None and linear_configured:
                raise Deferred("linear-act (no-linear-key)")
            elif linear is None:
                result, error = FAILED, "no-linear-key"
            else:
                try:
                    result, error, new = APPLIED, None, _post(request, linear)
                except LinearError as exc:
                    result, error = FAILED, str(exc)
    return AuditEntry(
        id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
        applied_at=heal.stamp(clock()), device=None, field=request.action, previous=request.expect_state,
        new=new, result=result, error=error, target="linear-act",
    )
