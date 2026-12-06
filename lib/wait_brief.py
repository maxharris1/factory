"""The brief a model writes for each wait on Max, and the gate it must pass (#3429).

`parse_brief` accepts one JSON object, optionally inside one backtick code
fence, whose keys are exactly the fields of `Brief`, `Recommendation` and
`Choice`. Anything else is `Rejected(reason)`. A `why` outside
`max_actions.WHYS` comes from our code, not the model, so it raises.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from lib.max_actions import WHYS, Why

RejectReason = Literal["not-json", "duplicate-key", "unknown-key", "missing-key", "wrong-type"]
Kind = Literal["action", "choice"]
Confidence = Literal["low", "medium", "high"]

FENCED_JSON = re.compile(r"```(?:json)?[ \t]*\n(.*)\n```", re.DOTALL)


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
        return _brief(_load(text))
    except _Reject as rejected:
        return Rejected(rejected.reason)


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
    recommended = top["recommended"]
    choices = top["choices"]
    action_context = top["action_context"]
    if not isinstance(choices, list) or not isinstance(action_context, dict):
        raise _Reject("wrong-type")
    return Brief(
        **{
            **top,
            "recommended": None if recommended is None else Recommendation(**_keys(recommended, Recommendation)),
            "choices": tuple(Choice(**_keys(choice, Choice)) for choice in choices),
            "action_context": MappingProxyType(action_context),
        }
    )
