from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeVar

from lib.load import is_strict_int
from lib.split_coverage import Deferral

if TYPE_CHECKING:
    from lib.factory_md import FactoryConfig
    from lib.initiative_requirements import Initiative
    from lib.orch_yml import Project

SCHEMA_VERSION = 1
DECISION_STATE = "waiting-max-size"

AncestryKind = Literal["split", "followup"]
_ANCESTRY_KINDS = frozenset(("split", "followup"))
_T = TypeVar("_T")


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _require_nonempty(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if not is_strict_int(value) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _freeze_tuple(values: Iterable[_T], name: str) -> tuple[_T, ...]:
    if isinstance(values, (str, bytes, bytearray)):
        raise TypeError(f"{name} must be an iterable of items, not {type(values).__name__}")
    if not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable, got {type(values).__name__}")
    return tuple(values)


def _freeze_ancestry(
    mapping: Mapping[str, Iterable[LinearAncestryEdge]],
) -> MappingProxyType[str, tuple[LinearAncestryEdge, ...]]:
    if not isinstance(mapping, Mapping):
        raise TypeError(f"ancestry must be a Mapping, got {type(mapping).__name__}")
    frozen: dict[str, tuple[LinearAncestryEdge, ...]] = {}
    for key, raw_edges in mapping.items():
        _require_nonempty(key, "ancestry key")
        edges = _freeze_tuple(raw_edges, f"ancestry[{key!r}]")
        for edge in edges:
            if not isinstance(edge, LinearAncestryEdge):
                raise TypeError(
                    f"ancestry[{key!r}] items must be LinearAncestryEdge, got {type(edge).__name__}"
                )
        frozen[key] = edges
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class LinearAncestryEdge:
    child_key: str
    parent_key: str
    kind: AncestryKind = "split"

    def __post_init__(self) -> None:
        _require_nonempty(self.child_key, "child_key")
        _require_nonempty(self.parent_key, "parent_key")
        if not isinstance(self.kind, str):
            raise TypeError(f"kind must be a str, got {type(self.kind).__name__}")
        if self.kind not in _ANCESTRY_KINDS:
            raise ValueError(f"kind must be one of {sorted(_ANCESTRY_KINDS)}, got {self.kind!r}")


@dataclass(frozen=True)
class LinearIssueSnapshot:
    repo: str
    issue_id: str
    identifier: str
    title: str
    description: str
    updated_at: str
    project_id: str | None = None
    team_id: str | None = None
    team_key: str | None = None
    assignee_id: str | None = None
    labels: tuple[str, ...] = ()
    state_name: str = ""
    state_type: str = ""
    url: str = ""
    blocked_by: tuple[str, ...] = ()
    target_branch: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _freeze_tuple(self.labels, "labels"))
        object.__setattr__(self, "blocked_by", _freeze_tuple(self.blocked_by, "blocked_by"))


@dataclass(frozen=True)
class LinearPlanSnapshot:
    comment_id: str
    plan_text: str
    author: str
    created_at: str
    edited_at: str | None = None
    plan_url: str = ""
    source_updated_at: str | None = None
    source_description_sha256: str | None = None
    source_intent_revision: str | None = None


@dataclass(frozen=True)
class LinearSplitTarget:
    factory: FactoryConfig
    project: Project
    target_child_state: str | None = None
    ancestry: Mapping[str, tuple[LinearAncestryEdge, ...]] = MappingProxyType({})
    initiative: Initiative | None = None
    deferrals: tuple[Deferral, ...] = ()
    expected_source_updated_at: str | None = None
    expected_source_revision: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "ancestry", _freeze_ancestry(self.ancestry))
        frozen_deferrals = _freeze_tuple(self.deferrals, "deferrals")
        for item in frozen_deferrals:
            if not isinstance(item, Deferral):
                raise TypeError(f"deferrals items must be Deferral, got {type(item).__name__}")
        object.__setattr__(self, "deferrals", frozen_deferrals)


@dataclass(frozen=True)
class NativeBlockerEdge:
    blocker_part_id: str | None
    blocker_issue_key: str | None
    blocked_part_id: str
    relation_type: Literal["blocks"] = "blocks"

    def __post_init__(self) -> None:
        _require_nonempty(self.blocked_part_id, "blocked_part_id")
        if not isinstance(self.relation_type, str):
            raise TypeError(f"relation_type must be a str, got {type(self.relation_type).__name__}")
        if self.relation_type != "blocks":
            raise ValueError(f"relation_type must be 'blocks', got {self.relation_type!r}")
        if self.blocker_part_id is not None:
            _require_nonempty(self.blocker_part_id, "blocker_part_id")
        if self.blocker_issue_key is not None:
            _require_nonempty(self.blocker_issue_key, "blocker_issue_key")
        if (self.blocker_part_id is None) == (self.blocker_issue_key is None):
            raise ValueError("exactly one of blocker_part_id or blocker_issue_key must be set")
