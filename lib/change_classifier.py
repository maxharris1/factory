from __future__ import annotations

import json
import math
import unicodedata
from dataclasses import dataclass, fields
from typing import Literal, TypeVar, cast, get_args

from lib.redact import redact
from lib.wait_brief import BIDI_CONTROLS, FENCED_JSON

RiskLevel = Literal["low", "high"]
Confidence = Literal["low", "medium", "high"]
RejectReason = Literal[
    "not-json",
    "duplicate-key",
    "unknown-key",
    "missing-key",
    "wrong-type",
    "bad-enum",
    "control",
    "empty",
    "oversize",
    "reason-mismatch",
    "scope-mismatch",
]
RISK_REASON_CAP = 400
DECISION_QUESTION_CAP = 300


@dataclass(frozen=True)
class Classification:
    risk_level: RiskLevel
    needs_human_risk: bool
    risk_reason: str
    needs_human_decision: bool
    decision_question: str
    ok_scope_preserved: bool | None
    confidence: Confidence


@dataclass(frozen=True)
class Classified:
    result: Classification


@dataclass(frozen=True)
class Rejected:
    reason: RejectReason


@dataclass(frozen=True)
class Failed:
    reason: str


class _Reject(Exception):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason)
        self.reason = reason


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    raw = dict(pairs)
    if len(raw) != len(pairs):
        raise _Reject("duplicate-key")
    return raw


def _finite(literal: str) -> float:
    number = float(literal)
    if not math.isfinite(number):
        raise _Reject("not-json")
    return number


def _load(text: str) -> dict[str, object]:
    stripped = text.replace("\r\n", "\n").strip(" \t\r\n")
    fenced = FENCED_JSON.fullmatch(stripped)
    try:
        raw = json.loads(
            fenced.group(1) if fenced else stripped,
            object_pairs_hook=_unique,
            parse_constant=_finite,
            parse_float=_finite,
        )
    except (ValueError, RecursionError) as error:
        raise _Reject("not-json") from error
    if not isinstance(raw, dict):
        raise _Reject("not-json")
    names = {field.name for field in fields(Classification)}
    if raw.keys() - names:
        raise _Reject("unknown-key")
    if names - raw.keys():
        raise _Reject("missing-key")
    return raw


def _bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise _Reject("wrong-type")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise _Reject("wrong-type")
    if any(unicodedata.category(ch) == "Cc" or ch in BIDI_CONTROLS for ch in value):
        raise _Reject("control")
    return value


T = TypeVar("T", bound=str)


def _literal(value: object, allowed: tuple[T, ...]) -> T:
    original = _string(value)
    safe = redact(original)
    if original not in allowed or safe not in allowed:
        raise _Reject("bad-enum")
    return cast(T, safe)


def _text(value: object, cap: int) -> str:
    text = redact(_string(value))
    if text and not text.strip():
        raise _Reject("empty")
    if len(text) > cap:
        raise _Reject("oversize")
    return text


def parse_classification(raw_text: str, *, scope_check: bool = False) -> Classification | Rejected:
    try:
        raw = _load(raw_text)
        scope = raw["ok_scope_preserved"]
        result = Classification(
            risk_level=_literal(raw["risk_level"], get_args(RiskLevel)),
            needs_human_risk=_bool(raw["needs_human_risk"]),
            risk_reason=_text(raw["risk_reason"], RISK_REASON_CAP),
            needs_human_decision=_bool(raw["needs_human_decision"]),
            decision_question=_text(raw["decision_question"], DECISION_QUESTION_CAP),
            ok_scope_preserved=None if scope is None else _bool(scope),
            confidence=_literal(raw["confidence"], get_args(Confidence)),
        )
    except _Reject as error:
        return Rejected(error.reason)
    if result.needs_human_risk and not result.risk_reason:
        return Rejected("reason-mismatch")
    if result.needs_human_decision != bool(result.decision_question):
        return Rejected("reason-mismatch")
    if scope_check != (result.ok_scope_preserved is not None):
        return Rejected("scope-mismatch")
    return result
