"""The brief a model writes for each wait on Max, and the gate it must pass (#3429).

`parse_brief` accepts one JSON object, optionally inside one backtick code
fence, whose keys are exactly the fields of `Brief`, `Recommendation` and
`Choice`. Every accepted string passes through `lib.dashboard.redact` (imported
late). Text fields must be strings free of Unicode `Cc` and bidi control
characters, stay within their `Limit` cap without truncation after redaction,
and contain non-whitespace text unless the field is optional and empty.
`is_default` must be a bool, and `kind` and `confidence` must be one of their
literals both before and after redaction. `action_context` holds at most
`MAX_CONTEXT_KEYS` string values under `CONTEXT_KEY` names that redaction
leaves unchanged. A recommended action must exist in `max_actions.ACTIONS` and
apply to the wait's `why`. A brief has at most `MAX_CHOICES` choices with
distinct labels, and a question wait needs at least `QUESTION_MIN_CHOICES`.
A recommended choice names the label of the only default choice, and a brief
that recommends an action or nothing has no default. Anything else is
`Rejected(reason)`. A `why` outside `max_actions.WHYS` comes from our code,
not the model, so it raises.

The `wait_briefs` table in orch.db stores one brief per (repo, ticket_id,
wait_key) with its `Status`. `read_ready_briefs` only SELECTs: it matches
ready rows on the raw wait_key, re-runs `parse_brief` on each stored brief,
and drops any row that fails it.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import re
import sqlite3
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeVar, cast, get_args

from lib.max_actions import ACTIONS, WHYS, ActionName, Why

RejectReason = Literal[
    "not-json",
    "duplicate-key",
    "unknown-key",
    "missing-key",
    "context-size",
    "context-key",
    "wrong-type",
    "control",
    "empty",
    "oversize",
    "unknown-action",
    "action-not-applicable",
    "choice-count",
    "duplicate-label",
    "defaults",
]
Status = Literal["pending", "ready", "rejected", "failed", "stale"]
Kind = Literal["action", "choice"]
Confidence = Literal["low", "medium", "high"]

STATUSES: frozenset[Status] = frozenset(get_args(Status))
WAIT_BRIEFS_TABLE = "wait_briefs"
KINDS: frozenset[Kind] = frozenset(get_args(Kind))
CONFIDENCES: frozenset[Confidence] = frozenset(get_args(Confidence))
MAX_CONTEXT_KEYS = 6
MAX_CHOICES = 4
QUESTION_MIN_CHOICES = 2
CONTEXT_KEY = re.compile(r"[a-z_]{1,32}")
T = TypeVar("T", bound=str)

FENCED_JSON = re.compile(r"```(?:json)?[ \t]*\n(.*)\n```", re.DOTALL)
BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


@dataclass(frozen=True)
class Limit:
    cap: int
    required: bool = True


TLDR = Limit(200)
DECISION_PROMPT = Limit(240)
WHY_IT_MATTERS = Limit(400)
RECOMMENDED_ID = Limit(60)
RECOMMENDED_REASON = Limit(300)
LABEL = Limit(60)
DETAIL = Limit(200, required=False)
REPLY_TEXT = Limit(500)
CONTEXT_VALUE = Limit(200, required=False)


@dataclass(frozen=True)
class Rejected:
    reason: RejectReason


@dataclass(frozen=True)
class Recommendation:
    kind: Kind
    id: str
    reason: str


@dataclass(frozen=True)
class Choice:
    label: str
    detail: str
    reply_text: str
    is_default: bool


@dataclass(frozen=True)
class Brief:
    tldr: str
    decision_prompt: str
    why_it_matters: str
    recommended: Recommendation | None
    choices: tuple[Choice, ...]
    action_context: MappingProxyType[str, str]
    confidence: Confidence

    def as_dict(self) -> dict[str, object]:
        return copy.deepcopy(
            {
                **vars(self),
                "recommended": None if self.recommended is None else vars(self.recommended),
                "choices": [vars(choice) for choice in self.choices],
                "action_context": dict(self.action_context),
            }
        )


class _Reject(Exception):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason)
        self.reason: RejectReason = reason


def parse_brief(text: str, why: Why) -> Brief | Rejected:
    if why not in WHYS:
        raise ValueError(f"unknown wait reason: {why!r}")
    try:
        return _checked(_brief(_load(text)), why)
    except _Reject as rejected:
        return Rejected(rejected.reason)


def _checked(brief: Brief, why: Why) -> Brief:
    recommended = brief.recommended
    if recommended is not None and recommended.kind == "action":
        if recommended.id not in ACTIONS:
            raise _Reject("unknown-action")
        if why not in ACTIONS[cast(ActionName, recommended.id)].applies:
            raise _Reject("action-not-applicable")
    labels = [choice.label for choice in brief.choices]
    if len(labels) > MAX_CHOICES or (why == "question" and len(labels) < QUESTION_MIN_CHOICES):
        raise _Reject("choice-count")
    if len(set(labels)) != len(labels):
        raise _Reject("duplicate-label")
    chosen = [recommended.id] if recommended is not None and recommended.kind == "choice" else []
    if [choice.label for choice in brief.choices if choice.is_default] != chosen:
        raise _Reject("defaults")
    return brief


def _load(text: str) -> dict[str, object]:
    stripped = text.strip()
    fenced = FENCED_JSON.fullmatch(stripped)
    try:
        raw = json.loads(
            fenced.group(1) if fenced else stripped,
            object_pairs_hook=_unique,
            parse_constant=_not_json,
            parse_float=_finite,
        )
    except (ValueError, RecursionError) as error:
        raise _Reject("not-json") from error
    if not isinstance(raw, dict):
        raise _Reject("not-json")
    return raw


def _not_json(literal: str) -> object:
    raise _Reject("not-json")


def _finite(literal: str) -> float:
    number = float(literal)
    if not math.isfinite(number):
        raise _Reject("not-json")
    return number


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    raw = dict(pairs)
    if len(raw) != len(pairs):
        raise _Reject("duplicate-key")
    return raw


def _keys(raw: object, shape: type) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise _Reject("wrong-type")
    names = {field.name for field in dataclasses.fields(shape)}
    if raw.keys() - names:
        raise _Reject("unknown-key")
    if names - raw.keys():
        raise _Reject("missing-key")
    return raw


def _brief(raw: dict[str, object]) -> Brief:
    top = _keys(raw, Brief)
    choices = top["choices"]
    if not isinstance(choices, list):
        raise _Reject("wrong-type")
    return Brief(
        tldr=_text(top["tldr"], TLDR),
        decision_prompt=_text(top["decision_prompt"], DECISION_PROMPT),
        why_it_matters=_text(top["why_it_matters"], WHY_IT_MATTERS),
        recommended=_recommendation(top["recommended"]),
        choices=tuple(_choice(choice) for choice in choices),
        action_context=_context(top["action_context"]),
        confidence=_literal(top["confidence"], CONFIDENCES),
    )


def _recommendation(raw: object) -> Recommendation | None:
    if raw is None:
        return None
    fields = _keys(raw, Recommendation)
    return Recommendation(
        kind=_literal(fields["kind"], KINDS),
        id=_text(fields["id"], RECOMMENDED_ID),
        reason=_text(fields["reason"], RECOMMENDED_REASON),
    )


def _choice(raw: object) -> Choice:
    fields = _keys(raw, Choice)
    return Choice(
        label=_text(fields["label"], LABEL),
        detail=_text(fields["detail"], DETAIL),
        reply_text=_text(fields["reply_text"], REPLY_TEXT),
        is_default=_bool(fields["is_default"]),
    )


def _context(raw: object) -> MappingProxyType[str, str]:
    if not isinstance(raw, dict):
        raise _Reject("wrong-type")
    if len(raw) > MAX_CONTEXT_KEYS:
        raise _Reject("context-size")
    if not all(CONTEXT_KEY.fullmatch(key) and _redact(key) == key for key in raw):
        raise _Reject("context-key")
    return MappingProxyType({key: _text(value, CONTEXT_VALUE) for key, value in raw.items()})


def _literal(value: object, allowed: frozenset[T]) -> T:
    if not isinstance(value, str) or value not in allowed:
        raise _Reject("wrong-type")
    redacted = _redact(value)
    if redacted not in allowed:
        raise _Reject("wrong-type")
    return cast(T, redacted)


def _redact(text: str) -> str:
    from lib.dashboard import redact

    return redact(text)


def _text(value: object, limit: Limit) -> str:
    if not isinstance(value, str):
        raise _Reject("wrong-type")
    if any(unicodedata.category(ch) == "Cc" or ch in BIDI_CONTROLS for ch in value):
        raise _Reject("control")
    text = _redact(value)
    if (limit.required or text) and not text.strip():
        raise _Reject("empty")
    if len(text) > limit.cap:
        raise _Reject("oversize")
    return text


def _bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise _Reject("wrong-type")
    return value


def ensure_table(connection: sqlite3.Connection) -> None:
    statuses = ", ".join(f"'{status}'" for status in sorted(STATUSES))
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {WAIT_BRIEFS_TABLE} (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            wait_key TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ({statuses})),
            input_json TEXT NOT NULL,
            brief_json TEXT,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            detail TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (repo, ticket_id, wait_key)
        )
        """
    )
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS wait_briefs_status ON {WAIT_BRIEFS_TABLE} (status, updated_at)"
    )


def stored_brief(brief_json: object, why: Why, updated_at: object) -> dict[str, object] | None:
    if not isinstance(brief_json, str):
        return None
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)) or not math.isfinite(updated_at):
        return None
    parsed = parse_brief(brief_json, why)
    if isinstance(parsed, Rejected):
        return None
    return {**parsed.as_dict(), "status": "ready", "updated_at": float(updated_at)}


def read_ready_briefs(
    connection: sqlite3.Connection,
    waits: Mapping[tuple[str, str], tuple[str, Why]],
    *,
    tables: Collection[str] | None = None,
) -> dict[tuple[str, str], dict[str, object]]:
    if not waits:
        return {}
    if tables is None:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (WAIT_BRIEFS_TABLE,)
            )
        }
    if WAIT_BRIEFS_TABLE not in tables:
        return {}
    found: dict[tuple[str, str], dict[str, object]] = {}
    rows = connection.execute(
        f"SELECT repo, ticket_id, wait_key, brief_json, updated_at FROM {WAIT_BRIEFS_TABLE} "
        "WHERE status = 'ready' ORDER BY updated_at DESC, repo ASC"
    )
    for repo, ticket_id, key, brief_json, updated_at in rows:
        ticket = (str(repo).casefold(), str(ticket_id))
        if ticket in found or ticket not in waits:
            continue
        wanted, why = waits[ticket]
        if not isinstance(key, str) or key != wanted:
            continue
        brief = stored_brief(brief_json, why, updated_at)
        if brief is not None:
            found[ticket] = brief
    return found
