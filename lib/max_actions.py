"""What Max can do from the dashboard for a ticket that waits on him (#822).

Each ticket that waits on Max or is paused gets a `wait`: why it waits
(`Why`) and the comment that explains it. A wait's comment id is a GitHub
comment id or a Linear comment UUID. `ACTIONS` names, for every action,
the reasons it applies to. `applicable` reads that table, and the
snapshot writes its answer onto the ticket row as `actions`, so the
Inbox screen and deploy/factory-dashboard-http.py read one list.

The server builds each action's comment body itself; it is one standard
library file and cannot import this module, so tests/test_max_actions.py
checks that its table matches this one.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, get_args

from lib.dashboard_config import GITHUB_LOGIN, is_approver
from lib.dispatch.constants import HANDED_OFF_EXTERNALLY, NOT_STARTED, TERMINAL_STATES
from lib.handoff import STATES as WORKFLOW_STATES
from lib.pr_title import read_sources
from lib.queue import SLOTS_TABLE
from lib.redact import redact, redact_identifier, redact_key_blocks
from lib.secret_scan import PATTERNS as SECRET_PATTERNS

if TYPE_CHECKING:
    from lib.orch_yml import Approvals

Why = Literal[
    "awaiting-ok",
    "visual-qa-review",
    "plan-size",
    "question",
    "qa-parked",
    "repeat-stop",
    "unsat",
    "capped",
    "blocked",
    "stuck",
    "waiting-external",
]
WHYS: tuple[Why, ...] = (
    "awaiting-ok",
    "visual-qa-review",
    "plan-size",
    "question",
    "qa-parked",
    "repeat-stop",
    "unsat",
    "capped",
    "blocked",
    "stuck",
    "waiting-external",
)

ActionName = Literal[
    "ok", "request-changes", "rerun-qa", "approve-plan", "split", "change-criterion", "another-round", "overrule",
    "split-stop", "answer", "retry", "resume", "waive-qa", "close", "hand-off",
]


@dataclass(frozen=True)
class ActionSpec:
    label: str
    applies: frozenset[Why]
    head_bound: bool = False
    idle: bool = False
    stop_bound: bool = False
    needs_words: bool = False


ACTIONS: dict[ActionName, ActionSpec] = {
    "ok": ActionSpec("Merge OK", frozenset({"awaiting-ok", "visual-qa-review"}), head_bound=True),
    "request-changes": ActionSpec("Request changes", frozenset({"visual-qa-review"}), head_bound=True,
                                    needs_words=True),
    "rerun-qa": ActionSpec("Re-run QA", frozenset({"visual-qa-review"}), head_bound=True),
    "approve-plan": ActionSpec("Approve plan as-is", frozenset({"plan-size"})),
    "split": ActionSpec("Split", frozenset({"plan-size"})),
    "change-criterion": ActionSpec("Change the criterion", frozenset({"unsat"}), idle=True, stop_bound=True,
                                     needs_words=True),
    "another-round": ActionSpec("Another round", frozenset({"capped", "repeat-stop", "unsat"})),
    "overrule": ActionSpec("Overrule the finding", frozenset({"repeat-stop", "capped"}), idle=True),
    "split-stop": ActionSpec("Split", frozenset({"repeat-stop", "capped", "unsat"}), idle=True),
    "answer": ActionSpec("Answer", frozenset({"question", "qa-parked"}), needs_words=True),
    "retry": ActionSpec("Requeue", frozenset({"stuck"})),
    "resume": ActionSpec("Resume", frozenset({"blocked"})),
    "waive-qa": ActionSpec("Waive QA", frozenset({"qa-parked"}), head_bound=True),
    "close": ActionSpec("Close", frozenset(WHYS)),
    "hand-off": ActionSpec("Hand off", frozenset(WHYS)),
}

_PARKED: dict[str, Why] = {
    "waiting-max-size": "plan-size",
    "waiting-max-repeat": "repeat-stop",
    "waiting-max-unsat": "unsat",
}


@dataclass(frozen=True)
class Wait:
    why: Why
    comment_id: str | None = None
    detail: str | None = None

    def as_dict(self) -> dict:
        return {"why": self.why, "comment_id": self.comment_id, "detail": self.detail}


HAND_OFF_FROM = ("waiting-max", "awaiting-ok", "capped", "blocked", "waiting-external")
FIRST_QUESTIONS_PAUSE = (None, "clarify")


def past_go(state: str | None, paused_action: str | None) -> bool:
    if state in NOT_STARTED:
        return False
    return not (state == "waiting-max" and paused_action in FIRST_QUESTIONS_PAUSE)


def may_hand_off(
    state: str | None, stuck: bool, paused_action: str | None, job_in_flight: bool
) -> bool:
    if job_in_flight or not past_go(state, paused_action):
        return False
    if state in HAND_OFF_FROM:
        return True
    return stuck and state not in TERMINAL_STATES and state not in ("handed-off", HANDED_OFF_EXTERNALLY)


def applicable(
    wait: Wait | None,
    *,
    hand_off: bool,
    running: bool = False,
    stopping: bool = False,
) -> list[ActionName]:
    if wait is None:
        return []
    return [
        name for name, spec in ACTIONS.items()
        if wait.why in spec.applies
        and (hand_off or name != "hand-off")
        and not ((running or stopping) and spec.idle)
        and not (stopping and name in ("retry", "hand-off"))
    ]


COMMENT_ID = re.compile(r"[0-9]{1,20}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class CommentId(str):
    pass


def public_comment_id(value: object) -> CommentId | None:
    return CommentId(value) if isinstance(value, str) and COMMENT_ID.fullmatch(value) else None


def wait_of(
    state: str,
    stuck: bool,
    *,
    stuck_reason: str | None = None,
    stuck_comment_id: str | None = None,
    question_id: str | None = None,
    parked_outcome: str | None = None,
    approve_comment_id: str | None = None,
    hold_reasons: str | None = None,
    stop_comment_id: str | None = None,
    queue_hold_head: str | None = None,
    qa_parked: bool = False,
) -> Wait | None:
    """Why a ticket in `state` waits on Max, or None when it does not.
    `parked_outcome` is the plan or review outcome recorded for the comment
    that parked it at waiting-max."""
    if stuck:
        return Wait("stuck", stuck_comment_id, stuck_reason)
    if state == "waiting-max":
        if parked := _PARKED.get(parked_outcome or ""):
            return Wait(parked, question_id)
        if qa_parked:
            return Wait("qa-parked", question_id)
        return Wait("question", question_id)
    if state == "awaiting-ok":
        reasons = {part.strip() for part in (hold_reasons or "").split(",") if part.strip()}
        if "visual-qa-review" in reasons:
            return Wait("visual-qa-review", approve_comment_id, "visual-qa-review")
        return Wait("awaiting-ok", approve_comment_id)
    if state == "merge-queue" and queue_hold_head:
        return Wait("awaiting-ok", approve_comment_id)
    if state in ("capped", "blocked"):
        return Wait(state, stop_comment_id or question_id)
    if state == "waiting-external":
        return Wait(state, question_id)
    return None


@dataclass(frozen=True)
class TicketWait:
    state: str
    wait: Wait | None
    actions: list[ActionName]


def ticket_wait_of(
    state: str,
    stuck: bool,
    reason: str | None,
    paused_action: str | None,
    facts: Mapping[str, str | None],
) -> TicketWait:
    wait = wait_of(
        state, stuck,
        stuck_reason=reason,
        stuck_comment_id=public_comment_id(facts.get("stuck_comment_id")),
        question_id=public_comment_id(facts.get("question_id")),
        parked_outcome=facts.get("parked"),
        approve_comment_id=public_comment_id(facts.get("approve_comment_id")),
        hold_reasons=facts.get("hold_reasons"),
        stop_comment_id=public_comment_id(facts.get("stop_comment_id")),
        queue_hold_head=facts.get("queue_hold_head"),
        qa_parked=facts.get("qa_parked") is not None,
    )
    running = facts.get("running") is not None
    stopping = facts.get("stopping") is not None
    shown = state if state in WORKFLOW_STATES else "other"
    return TicketWait(shown, wait, applicable(
        wait,
        hand_off=may_hand_off(state, stuck, paused_action, running or stopping),
        running=running,
        stopping=stopping,
    ))


ActionChannel = Literal["pre-pr-linear", "pr-backed", "github-issue"]
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")
_ISSUE_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
_HEAD = re.compile(r"[0-9a-f]{40}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
_ASKED_HEAD = {"awaiting-ok": "hold_head", "visual-qa-review": "hold_head", "qa-parked": "paused_head"}


@dataclass(frozen=True)
class TicketActionContext:
    repo: str
    ticket_id: str
    tracker: str
    pr_number: str | None
    channel: ActionChannel
    head: str | None
    ticket_wait: TicketWait


def _identifier_secret_pattern(secret: re.Pattern[bytes]) -> re.Pattern[bytes]:
    # Underscores can separate identifiers and also occur inside a token.
    pattern = secret.pattern
    if pattern.startswith(rb"\b"):
        pattern = rb"(?<![A-Za-z0-9])" + pattern.removeprefix(rb"\b")
    if pattern.endswith(rb"\b"):
        pattern = pattern.removesuffix(rb"\b") + rb"(?![A-Za-z0-9])"
    return re.compile(pattern, secret.flags)


_IDENTIFIER_SECRETS = tuple(_identifier_secret_pattern(secret) for _, secret in SECRET_PATTERNS)


def _valid_identifier(pattern: re.Pattern[str], value: object) -> bool:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        return False
    encoded = value.encode("ascii")
    return not any(secret.search(encoded) for secret in _IDENTIFIER_SECRETS)


@dataclass(frozen=True)
class ActionBinding:
    project: str
    ticket_id: str
    channel: ActionChannel
    head: str | None
    wait_state: str
    wait_why: Why
    wait_comment_id: str | None
    action: ActionName

    def __post_init__(self) -> None:
        if not _valid_identifier(_REPO, self.project):
            raise ValueError("invalid project")
        if not isinstance(self.channel, str) or self.channel not in get_args(ActionChannel):
            raise ValueError("invalid channel")
        linear = self.channel == "pre-pr-linear"
        if not isinstance(self.ticket_id, str) or not (
            (self.channel != "github-issue" and _LINEAR_KEY.fullmatch(self.ticket_id))
            or (not linear and _ISSUE_NUMBER.fullmatch(self.ticket_id))
        ):
            raise ValueError("invalid ticket for channel")
        if self.head is not None and (
            self.channel != "pr-backed" or not isinstance(self.head, str) or not _HEAD.fullmatch(self.head)
        ):
            raise ValueError("invalid head")
        if not isinstance(self.wait_state, str) or self.wait_state not in (*WORKFLOW_STATES, "other"):
            raise ValueError("invalid wait state")
        if not isinstance(self.wait_why, str) or self.wait_why not in WHYS:
            raise ValueError("invalid wait reason")
        if self.wait_comment_id is not None and public_comment_id(self.wait_comment_id) is None:
            raise ValueError("invalid wait comment")
        spec = ACTIONS.get(self.action) if isinstance(self.action, str) else None
        if spec is None or self.wait_why not in spec.applies:
            raise ValueError("invalid action for wait")
        if spec.head_bound and self.head is None:
            raise ValueError("action requires a head")
        if linear and spec.stop_bound:
            raise ValueError("stop-bound action unavailable before a Linear PR")
        if spec.stop_bound and self.wait_comment_id is None:
            raise ValueError("action requires a stop comment")

    @property
    def binding_key(self) -> str:
        canonical = json.dumps([
            "factory-operator-binding/v1", self.project.casefold(), self.ticket_id, self.channel,
            self.head, self.wait_state, self.wait_why, self.wait_comment_id, self.action,
        ], separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def binding_for(context: TicketActionContext, action: ActionName) -> ActionBinding:
    ticket = context.ticket_wait
    if ticket.wait is None or action not in ticket.actions:
        raise ValueError("action not offered")
    return ActionBinding(
        context.repo, context.ticket_id, context.channel, context.head,
        ticket.state, ticket.wait.why, ticket.wait.comment_id, action,
    )


SubmissionState = Literal["pending", "spooled", "submitted", "timeout_uncertain", "refused", "failed", "unknown"]
_RECEIPT_SCHEMA = "factory-operator-receipt/v1"
_BINDING_FIELDS = ("project", "ticket_id", "channel", "head", "wait_state", "wait_why", "wait_comment_id", "action")
_SUBMISSION_FIELDS = ("actor", "request_id", "created_at", "submission_state", "comment_id", "http_status")
RECEIPT_KEYS = frozenset(("schema", "binding_key", *_BINDING_FIELDS, *_SUBMISSION_FIELDS))


def _valid_http_status(value: object) -> bool:
    return type(value) is int and 100 <= value <= 599


@dataclass(frozen=True)
class OperatorActionReceipt:
    binding: ActionBinding
    actor: str
    request_id: str
    created_at: int
    submission_state: SubmissionState
    comment_id: str | None
    http_status: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.binding, ActionBinding):
            raise ValueError("invalid binding")
        if not _valid_identifier(GITHUB_LOGIN, self.actor):
            raise ValueError("invalid actor")
        if not _valid_identifier(_REQUEST_ID, self.request_id):
            raise ValueError("invalid request id")
        if type(self.created_at) is not int or self.created_at < 0:
            raise ValueError("invalid creation time")
        if not isinstance(self.submission_state, str) or self.submission_state not in get_args(SubmissionState):
            raise ValueError("invalid submission state")
        if self.comment_id is not None and public_comment_id(self.comment_id) is None:
            raise ValueError("invalid comment")
        if self.http_status is not None and not _valid_http_status(self.http_status):
            raise ValueError("invalid HTTP status")

    def as_dict(self) -> dict:
        return {
            "schema": _RECEIPT_SCHEMA,
            "binding_key": self.binding.binding_key,
            **{key: getattr(self.binding, key) for key in _BINDING_FIELDS},
            **{key: getattr(self, key) for key in _SUBMISSION_FIELDS},
        }

    @classmethod
    def from_dict(cls, data: object) -> OperatorActionReceipt:
        if not isinstance(data, dict) or data.keys() != RECEIPT_KEYS or data["schema"] != _RECEIPT_SCHEMA:
            raise ValueError("invalid receipt schema or keys")
        binding = ActionBinding(**{key: data[key] for key in _BINDING_FIELDS})
        if data["binding_key"] != binding.binding_key:
            raise ValueError("binding key mismatch")
        return cls(binding, **{key: data[key] for key in _SUBMISSION_FIELDS})


_BINDING_KEY = re.compile(r"[0-9a-f]{64}")
_MAX_RECEIPT_BYTES = 16 * 1024
_ROOT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_LOCK_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class ReceiptStoreError(Exception):
    pass


def _require_private(info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ReceiptStoreError("receipt store has a foreign owner or loose mode")


class PrivateReceiptStore:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)

    @contextmanager
    def _open_root(self, *, create: bool = False) -> Iterator[int]:
        if create:
            with suppress(FileExistsError):
                os.mkdir(self._root, 0o700)
        fd = os.open(self._root, _ROOT_FLAGS)
        try:
            _require_private(os.fstat(fd))
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def locked(self, binding: ActionBinding) -> Iterator[None]:
        try:
            with self._open_root(create=True) as root:
                fd = os.open(f".{binding.binding_key}.lock", _LOCK_FLAGS, 0o600, dir_fd=root)
        except OSError as error:
            raise ReceiptStoreError("receipt lock failed") from error
        try:
            _require_private(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as error:
                raise ReceiptStoreError("receipt lock failed") from error
            yield
        finally:
            os.close(fd)

    def write(self, receipt: OperatorActionReceipt) -> None:
        key = receipt.binding.binding_key
        content = json.dumps(receipt.as_dict(), sort_keys=True, separators=(",", ":")).encode("ascii")
        temp = f".{key}.{secrets.token_hex(6)}.tmp"
        try:
            with self._open_root(create=True) as root:
                fd = os.open(temp, _CREATE_FLAGS, 0o600, dir_fd=root)
                try:
                    with open(fd, "wb") as file:
                        os.fchmod(fd, 0o600)
                        file.write(content)
                        file.flush()
                        os.fsync(fd)
                    os.replace(temp, f"{key}.json", src_dir_fd=root, dst_dir_fd=root)
                except BaseException:
                    with suppress(FileNotFoundError):
                        os.unlink(temp, dir_fd=root)
                    raise
                os.fsync(root)
        except OSError as error:
            raise ReceiptStoreError("receipt write failed") from error

    def read(self, binding_key: str) -> OperatorActionReceipt | None:
        if not isinstance(binding_key, str) or not _BINDING_KEY.fullmatch(binding_key):
            raise ReceiptStoreError("invalid binding key")
        try:
            with self._open_root() as root:
                fd = os.open(f"{binding_key}.json", _READ_FLAGS, dir_fd=root)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        raise ReceiptStoreError("receipt is not a regular file")
                    _require_private(info)
                    with open(fd, "rb", closefd=False) as file:
                        content = file.read(_MAX_RECEIPT_BYTES + 1)
                finally:
                    os.close(fd)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ReceiptStoreError("receipt read failed") from error
        if len(content) > _MAX_RECEIPT_BYTES:
            raise ReceiptStoreError("receipt is too large")
        try:
            receipt = OperatorActionReceipt.from_dict(json.loads(content))
        except (ValueError, RecursionError):
            raise ReceiptStoreError("receipt content is invalid") from None
        if receipt.binding.binding_key != binding_key:
            raise ReceiptStoreError("receipt belongs to another binding")
        return receipt


_SPLIT_SCHEMA = "factory-linear-split-receipt/v1"
_SPLIT_FIELDS = ("repo", "parent_ticket_id", "plan_comment_id", "fingerprint", "decision_id", "actor", "stopped")
_PART_ID = re.compile(r"part-[1-9][0-9]*")
_MAX_LINEAR_SPLIT_RECEIPT_BYTES = 64 * 1024


def _split_token(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and " " not in value


def _split_fields(data: object, keys: set[str]) -> dict:
    if not isinstance(data, dict) or data.keys() != keys:
        raise ValueError("invalid split receipt fields")
    return data


def _render_split_field(value: str) -> str:
    return redact_identifier(value, secret_patterns=_IDENTIFIER_SECRETS)


@dataclass(frozen=True)
class LinearSplitChildReceipt:
    part_id: str
    issue_key: str
    branch: str
    status: Literal["created", "adopted"]

    def __post_init__(self) -> None:
        if not _valid_identifier(_PART_ID, self.part_id) or not _valid_identifier(_LINEAR_KEY, self.issue_key):
            raise ValueError("invalid split child identity")
        if not _split_token(self.branch) or self.status not in ("created", "adopted"):
            raise ValueError("invalid split child branch or status")

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> LinearSplitChildReceipt:
        return cls(**_split_fields(data, {"part_id", "issue_key", "branch", "status"}))


@dataclass(frozen=True)
class LinearSplitBlockerReceipt:
    blocker: str
    blocked: str
    status: Literal["added", "present", "missing"]
    relation_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for endpoint in (self.blocker, self.blocked):
            if not (_valid_identifier(_PART_ID, endpoint) or _valid_identifier(_LINEAR_KEY, endpoint)):
                raise ValueError("invalid split blocker endpoint")
        ids = self.relation_ids
        if not isinstance(ids, tuple) or not all(map(_split_token, ids)) or len(set(ids)) != len(ids):
            raise ValueError("invalid split relation ids")
        if self.status not in ("added", "present", "missing"):
            raise ValueError("invalid split blocker status")
        if (self.status == "added" and not ids) or (self.status == "missing" and ids):
            raise ValueError("split blocker status disagrees with relation ids")

    def as_dict(self) -> dict:
        return {"blocker": self.blocker, "blocked": self.blocked,
                "status": self.status, "relation_ids": list(self.relation_ids)}

    @classmethod
    def from_dict(cls, data: object) -> LinearSplitBlockerReceipt:
        row = _split_fields(data, {"blocker", "blocked", "status", "relation_ids"})
        if not isinstance(row["relation_ids"], list):
            raise ValueError("expected a list of split relation ids")
        return cls(row["blocker"], row["blocked"], row["status"], tuple(row["relation_ids"]))


@dataclass(frozen=True)
class LinearSplitReceipt:
    repo: str
    parent_ticket_id: str
    plan_comment_id: str
    fingerprint: str
    decision_id: str
    actor: str
    children: tuple[LinearSplitChildReceipt, ...] = ()
    blockers: tuple[LinearSplitBlockerReceipt, ...] = ()
    stopped: str | None = None

    def __post_init__(self) -> None:
        if not _valid_identifier(_REPO, self.repo) or not _valid_identifier(_LINEAR_KEY, self.parent_ticket_id):
            raise ValueError("invalid split parent")
        if not isinstance(self.fingerprint, str) or not _BINDING_KEY.fullmatch(self.fingerprint):
            raise ValueError("invalid split fingerprint")
        if not all(map(_split_token, (self.plan_comment_id, self.decision_id, self.actor))):
            raise ValueError("invalid split decision")
        if self.stopped is not None and not (
            isinstance(self.stopped, str) and self.stopped.strip() and self.stopped.isprintable()
        ):
            raise ValueError("invalid split stop reason")
        for rows, kind in ((self.children, LinearSplitChildReceipt), (self.blockers, LinearSplitBlockerReceipt)):
            if not isinstance(rows, tuple) or not all(isinstance(row, kind) for row in rows):
                raise ValueError("invalid split receipt rows")
        if (
            len({c.part_id for c in self.children}) != len(self.children)
            or len({c.issue_key for c in self.children}) != len(self.children)
        ):
            raise ValueError("duplicate split child")
        if len({(b.blocker, b.blocked) for b in self.blockers}) != len(self.blockers):
            raise ValueError("duplicate split blocker")

    @property
    def receipt_key(self) -> str:
        canonical = json.dumps([
            _SPLIT_SCHEMA, self.repo.casefold(), self.parent_ticket_id, self.plan_comment_id, self.fingerprint,
        ], separators=(",", ":"))
        return hashlib.sha256(canonical.encode("ascii")).hexdigest()

    def as_dict(self) -> dict:
        return {
            "schema": _SPLIT_SCHEMA, "receipt_key": self.receipt_key,
            **{name: getattr(self, name) for name in _SPLIT_FIELDS},
            "children": [child.as_dict() for child in self.children],
            "blockers": [edge.as_dict() for edge in self.blockers],
        }

    @classmethod
    def from_dict(cls, data: object) -> LinearSplitReceipt:
        row = _split_fields(data, {"schema", "receipt_key", "children", "blockers", *_SPLIT_FIELDS})
        if row["schema"] != _SPLIT_SCHEMA or not all(isinstance(row[k], list) for k in ("children", "blockers")):
            raise ValueError("invalid split receipt schema")
        receipt = cls(
            **{name: row[name] for name in _SPLIT_FIELDS},
            children=tuple(LinearSplitChildReceipt.from_dict(c) for c in row["children"]),
            blockers=tuple(LinearSplitBlockerReceipt.from_dict(b) for b in row["blockers"]),
        )
        if row["receipt_key"] != receipt.receipt_key:
            raise ValueError("split receipt key mismatch")
        return receipt

    def render(self) -> str:
        lines = [
            f"split: {_render_split_field(self.repo)} {self.parent_ticket_id} "
            f"plan={_render_split_field(self.plan_comment_id)} fingerprint={self.fingerprint} "
            f"decision={_render_split_field(self.decision_id)} actor={_render_split_field(self.actor)}"
        ]
        if self.stopped is not None:
            reason = redact(redact_key_blocks([self.stopped])[0])
            lines.append(f"stopped: {_render_split_field(reason)}")
        for child in self.children:
            lines.append(f"child: {child.part_id} {child.issue_key} "
                         f"branch={_render_split_field(child.branch)} status={child.status}")
        for edge in self.blockers:
            relations = ",".join(map(_render_split_field, edge.relation_ids)) or "none"
            lines.append(f"blocker: {edge.blocker} -> {edge.blocked} status={edge.status} relations={relations}")
        return "\n".join(lines) + "\n"


def _split_basename(key: str) -> str:
    if not isinstance(key, str) or not _BINDING_KEY.fullmatch(key):
        raise ReceiptStoreError("invalid split receipt key")
    return f"split-{key}"


def _require_split_file(fd: int) -> None:
    info = os.fstat(fd)
    _require_private(info)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ReceiptStoreError("expected a private regular split receipt file")


def _read_split_bytes(root: int, filename: str) -> bytes | None:
    try:
        fd = os.open(filename, _READ_FLAGS, dir_fd=root)
    except FileNotFoundError:
        return None
    try:
        _require_split_file(fd)
        with open(fd, "rb", closefd=False) as file:
            content = file.read(_MAX_LINEAR_SPLIT_RECEIPT_BYTES + 1)
    finally:
        os.close(fd)
    if len(content) > _MAX_LINEAR_SPLIT_RECEIPT_BYTES:
        raise ReceiptStoreError("split receipt is too large")
    return content


class LinearSplitReceiptStore:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)

    @contextmanager
    def _open_root(self, *, create: bool = False) -> Iterator[int]:
        if create:
            with suppress(FileExistsError):
                os.mkdir(self._root, 0o700)
        fd = os.open(self._root, _ROOT_FLAGS)
        try:
            info = os.fstat(fd)
            _require_private(info)
            if stat.S_IMODE(info.st_mode) & ~stat.S_ISGID != 0o700:
                raise ReceiptStoreError("expected a 0700 split receipt directory")
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def locked(self, receipt_key: str) -> Iterator[None]:
        name = _split_basename(receipt_key)
        try:
            with self._open_root(create=True) as root:
                fd = os.open(f".{name}.lock", _LOCK_FLAGS | os.O_NONBLOCK, 0o600, dir_fd=root)
        except OSError as error:
            raise ReceiptStoreError("split receipt lock failed") from error
        try:
            _require_split_file(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as error:
                raise ReceiptStoreError("split receipt lock failed") from error
            yield
        finally:
            os.close(fd)

    def write(self, receipt: LinearSplitReceipt) -> Path:
        name = _split_basename(receipt.receipt_key)
        filename = f"{name}.json"
        path = self._root / filename
        content = json.dumps(receipt.as_dict(), sort_keys=True, separators=(",", ":")).encode("ascii")
        if len(content) > _MAX_LINEAR_SPLIT_RECEIPT_BYTES:
            raise ReceiptStoreError("split receipt is too large")
        try:
            with self._open_root(create=True) as root:
                if _read_split_bytes(root, filename) == content:
                    return path
                temp = f".{name}.{secrets.token_hex(6)}.tmp"
                fd = os.open(temp, _CREATE_FLAGS, 0o600, dir_fd=root)
                try:
                    with open(fd, "wb") as file:
                        os.fchmod(fd, 0o600)
                        file.write(content)
                        file.flush()
                        os.fsync(fd)
                    os.replace(temp, filename, src_dir_fd=root, dst_dir_fd=root)
                except BaseException:
                    with suppress(FileNotFoundError):
                        os.unlink(temp, dir_fd=root)
                    raise
                os.fsync(root)
        except OSError as error:
            raise ReceiptStoreError("split receipt write failed") from error
        return path

    def read(self, receipt_key: str) -> LinearSplitReceipt | None:
        filename = f"{_split_basename(receipt_key)}.json"
        try:
            with self._open_root() as root:
                content = _read_split_bytes(root, filename)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ReceiptStoreError("split receipt read failed") from error
        if content is None:
            return None
        try:
            receipt = LinearSplitReceipt.from_dict(json.loads(content))
        except (ValueError, RecursionError):
            raise ReceiptStoreError("invalid split receipt content") from None
        if receipt.receipt_key != receipt_key:
            raise ReceiptStoreError("receipt belongs to another split")
        return receipt


def is_authorized_actor(actor: str, *, approver: str | None, approvals: Approvals | None) -> bool:
    return (
        approvals is not None
        and approver is not None
        and is_approver(actor, approver)
        and (not approvals.listed or approvals.may_approve(actor))
    )


def _action_channel(tracker: str, ticket_id: str, source: str, pr: str | None) -> ActionChannel | None:
    if tracker not in ("github", "linear"):
        return None
    if pr is not None:
        return "pr-backed" if _ISSUE_NUMBER.fullmatch(pr) else None
    if source.startswith("#"):
        return "github-issue" if tracker == "github" and _ISSUE_NUMBER.fullmatch(source[1:]) else None
    if tracker == "linear" and _LINEAR_KEY.fullmatch(ticket_id):
        return "pre-pr-linear"
    return None


@contextmanager
def _read_snapshot(connection: sqlite3.Connection) -> Iterator[None]:
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN")
    try:
        yield
    finally:
        connection.execute("ROLLBACK")


def ticket_action_context(
    connection: sqlite3.Connection, repo: str, ticket_id: str,
) -> TicketActionContext | None:
    try:
        return _read_action_context(connection, repo, ticket_id)
    except sqlite3.Error:
        return None


def _read_action_context(
    connection: sqlite3.Connection, repo: str, ticket_id: str,
) -> TicketActionContext | None:
    from lib.write_gate import recorded_refusal

    key = (repo.casefold(), str(ticket_id))
    with _read_snapshot(connection):
        rows = connection.execute(
            "SELECT tracker FROM tracked_tickets WHERE repo = ? COLLATE NOCASE AND ticket_id = ?", key,
        ).fetchall()
        if len(rows) != 1 or recorded_refusal(connection, *key) is not None:
            return None
        tracker = rows[0][0]
        default_pr = key[1] if tracker == "github" else None
        source, pr = read_sources(connection).get(key, ("", default_pr))
        channel = _action_channel(tracker, key[1], source, pr)
        if channel is None:
            return None
        facts = wait_facts(connection)
        found = _ticket_waits(connection, {key}, facts).get(key)
    if found is None:
        return None
    head_field = _ASKED_HEAD.get(found.wait.why) if found.wait else None
    head = facts.get(key, {}).get(head_field) if head_field else None
    if channel != "pr-backed" or not _HEAD.fullmatch(head or ""):
        head = None
    return TicketActionContext(*key, tracker, pr, channel, head, found)


Submitted = Literal["submitted", "spooled", "not_submitted", "unknown"]
Handled = Literal["handled", "not_handled", "unknown"]
Pickup = Literal["queued", "picked_up", "finished", "not_applicable", "unknown"]
WaitStatus = Literal["current", "stale", "unknown"]
RetryDecision = Literal[
    "allow_submit", "suppress_duplicate", "suppress_ambiguous", "refuse_stale_wait", "refuse_unauthorized",
]
_MAX_AUDIT_BYTES = 4 * 1024 * 1024
_AUDIT_PRECEDENCE = (None, "refused", "failed", "applied-missing-id")
_JOB_OUTCOMES = ("resumed-", "queued-", "answered-", "deduped-", "overruled-finding")


@dataclass(frozen=True)
class ReceiptReport:
    binding_key: str
    evidence: str
    decision: RetryDecision
    submitted: Submitted = "unknown"
    comment_id: CommentId | None = None
    handled: Handled = "unknown"
    outcome: str | None = None
    handled_at: float | None = None
    job_pickup: Pickup = "unknown"
    job_id: str | None = None
    job_state: str | None = None
    device: str | None = None
    job_event: str | None = None
    wait: WaitStatus = "unknown"


def reconcile_receipt(
    binding: ActionBinding,
    *,
    actor: str,
    approver: str | None,
    approvals: Approvals | None,
    db: str | os.PathLike[str],
    store: PrivateReceiptStore,
    audit_path: str | os.PathLike[str] | None = None,
    tracker_lookup: Callable[[OperatorActionReceipt], str | None] | None = None,
) -> ReceiptReport:
    key = binding.binding_key
    if not is_authorized_actor(actor, approver=approver, approvals=approvals):
        return ReceiptReport(key, "unauthorized", "refuse_unauthorized")
    try:
        receipt = store.read(key)
    except ReceiptStoreError:
        return ReceiptReport(key, "receipt-store-error", "suppress_ambiguous")
    submitted, comment_id, evidence = _submission(receipt, audit_path, tracker_lookup)
    try:
        with closing(sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            with _read_snapshot(connection):
                wait = _wait_status(connection, binding)
                progress = _progress(connection, binding, comment_id)
    except (sqlite3.Error, OSError):
        wait, progress = "unknown", {}
    decision = _retry_decision(submitted, progress.get("handled"), wait)
    return ReceiptReport(key, evidence, decision, submitted, comment_id, wait=wait, **progress)


Transport = Callable[[OperatorActionReceipt], tuple[int | None, str | None]]


def submit_guarded_action(
    binding: ActionBinding,
    *,
    actor: str,
    request_id: str,
    approver: str | None,
    approvals: Approvals | None,
    db: str | os.PathLike[str],
    store: PrivateReceiptStore,
    transport: Transport,
    clock: Callable[[], float] = time.time,
    audit_path: str | os.PathLike[str] | None = None,
    tracker_lookup: Callable[[OperatorActionReceipt], str | None] | None = None,
) -> ReceiptReport:
    """Send one authorized action, at most once while its outcome is posted or uncertain.

    `transport` gets the stored pending receipt and returns `(http_status, comment_id)`.
    """
    key = binding.binding_key
    if not is_authorized_actor(actor, approver=approver, approvals=approvals):
        return ReceiptReport(key, "unauthorized", "refuse_unauthorized")

    def reconcile() -> ReceiptReport:
        return reconcile_receipt(
            binding, actor=actor, approver=approver, approvals=approvals, db=db, store=store,
            audit_path=audit_path, tracker_lookup=tracker_lookup,
        )

    try:
        with store.locked(binding):
            before = reconcile()
            if before.decision != "allow_submit":
                return before
            pending = OperatorActionReceipt(binding, actor, request_id, int(clock()), "pending", None, None)
            _, _, evidence = _submission(pending, audit_path, None)
            if evidence != "receipt-pending":
                # An audit line from an earlier use of this ID would be read as this attempt's result.
                return replace(before, evidence=f"request-id-{evidence}", decision="suppress_ambiguous")
            store.write(pending)
    except ReceiptStoreError:
        return ReceiptReport(key, "receipt-store-error", "suppress_ambiguous")
    result = _send(transport, pending)
    with suppress(ReceiptStoreError), store.locked(binding):
        if store.read(key) == pending:
            store.write(result)
    return reconcile()


def _send(transport: Transport, pending: OperatorActionReceipt) -> OperatorActionReceipt:
    try:
        status, found = transport(pending)
    except OSError:
        return replace(pending, submission_state="timeout_uncertain")
    except Exception:
        return replace(pending, submission_state="unknown")
    comment_id = public_comment_id(found)
    if not _valid_http_status(status):
        status = None
    state: SubmissionState
    if comment_id:
        state = "submitted"
    elif status == 202 and pending.binding.channel == "pre-pr-linear":
        state = "spooled"
    elif status is None or 200 <= status < 300:
        state = "unknown"
    else:
        state = "refused" if 400 <= status < 500 else "failed"
    return replace(pending, submission_state=state, comment_id=comment_id, http_status=status)


def _retry_decision(submitted: Submitted, handled: Handled | None, wait: WaitStatus) -> RetryDecision:
    if submitted in ("submitted", "spooled") or handled == "handled":
        return "suppress_duplicate"
    if submitted == "unknown" or wait == "unknown":
        return "suppress_ambiguous"
    return "allow_submit" if wait == "current" else "refuse_stale_wait"


def _submission(
    receipt: OperatorActionReceipt | None,
    audit_path: str | os.PathLike[str] | None,
    tracker_lookup: Callable[[OperatorActionReceipt], str | None] | None,
) -> tuple[Submitted, CommentId | None, str]:
    if receipt is None:
        return "not_submitted", None, "no-receipt"
    if comment_id := public_comment_id(receipt.comment_id):
        return "submitted", comment_id, "receipt"
    audited = None
    if audit_path is not None and receipt.binding.channel == "pre-pr-linear":
        audited, comment_id = _audit_result(receipt, audit_path)
        if comment_id:
            return "submitted", comment_id, "audit"
    if tracker_lookup is not None:
        try:
            comment_id = public_comment_id(tracker_lookup(receipt))
        except Exception:
            return "unknown", None, "tracker-lookup-error"
        if comment_id:
            return "submitted", comment_id, "tracker"
    if audited is not None:
        return "not_submitted" if audited == "refused" else "unknown", None, f"audit-{audited}"
    state, status = receipt.submission_state, receipt.http_status
    if state == "spooled":
        return "spooled", None, "receipt-spooled"
    if state == "refused":
        return "not_submitted", None, "receipt-refused"
    if state == "submitted" or (status is not None and 200 <= status < 300):
        return "unknown", None, "http-status-insufficient"
    return "unknown", None, f"receipt-{state}"


def _audit_result(
    receipt: OperatorActionReceipt, path: str | os.PathLike[str],
) -> tuple[str | None, CommentId | None]:
    try:
        fd = os.open(path, _READ_FLAGS)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return "unreadable", None
            skipped = max(0, info.st_size - _MAX_AUDIT_BYTES)
            with open(fd, "rb", closefd=False) as file:
                file.seek(skipped)
                lines = file.read(_MAX_AUDIT_BYTES).splitlines()
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None, None
    except OSError:
        return "unreadable", None
    strongest = None
    for line in reversed(lines[1:] if skipped else lines):
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or entry.get("id") != receipt.request_id:
            continue
        result = entry.get("result")
        subject = tuple(entry.get(key) for key in ("target", "field", "device"))
        # settings_apply.run_pass refuses a file it cannot trust or parse without naming its target.
        if subject[:2] != ("linear-act", receipt.binding.action) and (subject, result) != ((None,) * 3, "refused"):
            continue
        if result == "applied":
            if comment_id := public_comment_id(entry.get("new")):
                return "applied", comment_id
            result = "applied-missing-id"
        elif result != "refused":
            result = "failed"
        strongest = max(strongest, result, key=_AUDIT_PRECEDENCE.index)
    return strongest, None


def _wait_status(connection: sqlite3.Connection, binding: ActionBinding) -> WaitStatus:
    try:
        if not {"tracked_tickets", "ticket_state"} <= _tables(connection):
            return "unknown"
        context = _read_action_context(connection, binding.project, binding.ticket_id)
    except sqlite3.Error:
        return "unknown"
    if context is None:
        return "stale"
    try:
        current = binding_for(context, binding.action)
    except ValueError:
        return "stale"
    return "current" if current.binding_key == binding.binding_key else "stale"


def _progress(connection: sqlite3.Connection, binding: ActionBinding, comment_id: CommentId | None) -> dict:
    tables = _tables(connection)
    if comment_id is None or "handled_comments" not in tables:
        return {}
    scope = (binding.project.lower(), binding.ticket_id, comment_id)
    where = "WHERE lower(repo) = ? AND ticket_id = ?"
    handled = connection.execute(
        f"SELECT outcome FROM handled_comments {where} AND comment_id = ?", scope,
    ).fetchone()
    if handled is None:
        return {"handled": "not_handled"}
    outcome = str(handled[0])
    found: dict = {"handled": "handled", "outcome": outcome}
    if "handled_times" in tables:
        row = connection.execute(f"SELECT handled_at FROM handled_times {where} AND comment_id = ?", scope).fetchone()
        found["handled_at"] = row and row[0]
    if not outcome.startswith(_JOB_OUTCOMES):
        return {**found, "job_pickup": "not_applicable"}
    if "jobs" not in tables:
        return found
    linked = "LIKE 't5:%'" if outcome.startswith("resumed-") else "NOT LIKE 't7:%'"
    job = connection.execute(
        f"SELECT id, state FROM jobs {where} AND source_comment_id = ? AND dedupe_key {linked} "
        "ORDER BY created_at, rowid LIMIT 1", scope,
    ).fetchone()
    if job is None:
        return found
    job_id, state = job
    device = event = None
    if SLOTS_TABLE in tables:
        device = connection.execute(f"SELECT device FROM {SLOTS_TABLE} WHERE job_id = ?", (job_id,)).fetchone()
    if "job_events" in tables:
        event = connection.execute(
            "SELECT event FROM job_events WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,),
        ).fetchone()
    if state in ("done", "failed", "cancelled"):
        pickup = "finished"
    elif state == "running" or device is not None:
        pickup = "picked_up"
    else:
        pickup = "queued" if state == "queued" else "unknown"
    return {
        **found, "job_pickup": pickup, "job_id": job_id, "job_state": state,
        "device": device and device[0], "job_event": event and event[0],
    }


def ticket_wait(connection: sqlite3.Connection, repo: str, ticket_id: str) -> TicketWait | None:
    key = (repo.casefold(), str(ticket_id))
    return ticket_waits(connection, [key]).get(key)


def ticket_waits(
    connection: sqlite3.Connection, keys: Collection[tuple[str, str]]
) -> dict[tuple[str, str], TicketWait]:
    wanted = {(repo.casefold(), str(ticket_id)) for repo, ticket_id in keys}
    if not wanted:
        return {}
    with _read_snapshot(connection):
        return _ticket_waits(connection, wanted)


def _ticket_waits(
    connection: sqlite3.Connection, wanted: set[tuple[str, str]],
    all_facts: dict[tuple[str, str], dict[str, str | None]] | None = None,
) -> dict[tuple[str, str], TicketWait]:
    from lib.dashboard import stuck_detail

    if not wanted or not {"tracked_tickets", "ticket_state"} <= _tables(connection):
        return {}
    matched = [
        (key, state, stuck, reason, paused_action)
        for repo, ticket_id, state, stuck, reason, paused_action in connection.execute(
            """
            SELECT tracked.repo, tracked.ticket_id,
                   COALESCE(state.workflow_state, 'intake'), COALESCE(state.stuck, 0),
                   state.stuck_reason, state.paused_action
            FROM tracked_tickets AS tracked
            LEFT JOIN ticket_state AS state
              ON state.repo = tracked.repo AND state.ticket_id = tracked.ticket_id
            """
        )
        if (key := (str(repo).casefold(), str(ticket_id))) in wanted
    ]
    if not matched:
        return {}
    if all_facts is None:
        all_facts = wait_facts(connection)
    return {
        key: ticket_wait_of(str(state), bool(stuck), stuck_detail(reason), paused_action, all_facts.get(key, {}))
        for key, state, stuck, reason, paused_action in matched
    }


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def wait_facts(connection: sqlite3.Connection) -> dict[tuple[str, str], dict[str, str | None]]:
    """(repo casefolded, ticket id) -> what `wait_of` reads from orch.db."""
    tables = _tables(connection)
    if "ticket_state" not in tables:
        return {}
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(ticket_state)")}

    def column(name: str) -> str:
        return f"state.{name}" if name in columns else "NULL"

    parked = " UNION ALL ".join(
        f"SELECT repo, ticket_id, comment_id, outcome FROM {table}"
        for table in ("plan_events", "review_events")
        if table in tables
    )
    holds = "ship_holds" in tables
    hold_columns = (
        {str(row[1]) for row in connection.execute("PRAGMA table_info(ship_holds)")}
        if holds
        else set()
    )
    hold_reasons_col = "hold.reasons" if "reasons" in hold_columns else "NULL"
    hold_head_col = "hold.head" if "head" in hold_columns else "NULL"
    stop = (
        """(SELECT stop.comment_id FROM review_events AS stop
             WHERE stop.repo = state.repo AND stop.ticket_id = state.ticket_id
               AND stop.outcome = CASE state.workflow_state
                   WHEN 'capped' THEN 'capped-review' WHEN 'blocked' THEN 'blocked-review' END
             ORDER BY stop.rowid DESC LIMIT 1)"""
        if "review_events" in tables
        else "NULL"
    )
    job_columns = (
        {str(row[1]) for row in connection.execute("PRAGMA table_info(jobs)")}
        if "jobs" in tables
        else set()
    )
    not_report_evidence = (
        " AND NOT (jobs.action = 'review'"
        " AND COALESCE(json_valid(jobs.detail), 0) = 1"
        " AND COALESCE(json_extract(jobs.detail, '$.source'), '') = 'qa-evidence'"
        " AND COALESCE(json_extract(jobs.detail, '$.qa_gate'), '') = 'report')"
        if {"action", "detail"} <= job_columns
        else ""
    )
    running = (
        f"""(SELECT 1 FROM jobs WHERE lower(jobs.repo) = state.repo
             AND jobs.ticket_id = state.ticket_id AND jobs.state = 'running'{not_report_evidence} LIMIT 1)"""
        if "jobs" in tables
        else "NULL"
    )
    stopping = (
        f"""(SELECT 1 FROM jobs
             JOIN {SLOTS_TABLE} AS slots ON slots.job_id = jobs.id
             WHERE lower(jobs.repo) = state.repo
               AND jobs.ticket_id = state.ticket_id
               AND jobs.state = 'cancelled'{not_report_evidence}
             LIMIT 1)"""
        if "jobs" in tables and SLOTS_TABLE in tables
        else "NULL"
    )
    no_waiver = (
        f"""AND NOT EXISTS (SELECT 1 FROM qa_waivers AS w
             WHERE w.repo = state.repo AND w.ticket_id = state.ticket_id
               AND w.head = {column("paused_head")})"""
        if "qa_waivers" in tables
        else ""
    )
    qa_parked = (
        f"""CASE WHEN state.workflow_state = 'waiting-max'
              AND {column("paused_action")} = 'qa'
              AND {column("paused_evidence_state")} IS NULL
              {no_waiver}
              AND COALESCE((SELECT r.state NOT IN ('queued', 'running')
                      AND COALESCE(r.result, '') NOT IN ('PASS', 'PARTIAL', 'FAIL')
                      AND NOT (r.state = 'reported' AND r.result IS NULL
                               AND COALESCE(r.reason, '') IN ('qa-not-required', 'qa-no-scenarios'))
                   FROM qa_runs AS r
                   WHERE r.repo = state.repo AND r.ticket_id = state.ticket_id
                     AND r.head = {column("paused_head")} AND r.arm = 'primary'
                   ORDER BY r.rowid DESC LIMIT 1), 0) = 1
              AND (SELECT COUNT(*)
                   FROM qa_runs AS r
                   WHERE r.repo = state.repo AND r.ticket_id = state.ticket_id
                     AND r.head = {column("paused_head")} AND r.arm = 'primary'
                     AND COALESCE(r.reason, '') <> 'resumed-qa'
                     AND (r.result = 'BLOCKED'
                          OR (r.state = 'cancelled' AND r.reason IN ('job-failed', 'job-cancelled')))) > 1
            THEN 1 END"""
        if "qa_runs" in tables
        else "NULL"
    )
    facts: dict[tuple[str, str], dict[str, str | None]] = {}
    for row in connection.execute(
        f"""
        SELECT state.repo, state.ticket_id,
               {column("paused_question_id")} AS question_id,
               {column("stuck_source_comment_id")} AS stuck_comment_id,
               {"parked.outcome" if parked else "NULL"} AS parked,
               {"hold.approve_comment_id" if holds else "NULL"} AS approve_comment_id,
               {hold_reasons_col} AS hold_reasons,
               {stop} AS stop_comment_id,
               {running} AS running,
               {stopping} AS stopping,
               {column("queue_hold_head")} AS queue_hold_head,
               {qa_parked} AS qa_parked,
               {hold_head_col} AS hold_head,
               {column("paused_head")} AS paused_head
        FROM ticket_state AS state
        {f'''LEFT JOIN ({parked}) AS parked
          ON parked.repo = state.repo AND parked.ticket_id = state.ticket_id
         AND parked.comment_id = {column("paused_question_id")}
         AND parked.outcome IN ({", ".join(repr(key) for key in _PARKED)})'''
         if parked else ""}
        {'''LEFT JOIN ship_holds AS hold
          ON hold.repo = state.repo AND hold.ticket_id = state.ticket_id'''
         if holds else ""}
        """
    ):
        facts[(str(row[0]).casefold(), str(row[1]))] = {
            key: None if value is None else str(value)
            for key, value in zip(
                ("question_id", "stuck_comment_id", "parked", "approve_comment_id",
                 "hold_reasons", "stop_comment_id", "running", "stopping", "queue_hold_head", "qa_parked",
                 "hold_head", "paused_head"),
                tuple(row)[2:],
            )
        }
    return facts
