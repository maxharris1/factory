"""QA journeys a ticket names at intake (#1029, F-21a).

A ticket's `Features:` line names journeys from the project's feature map,
the `features/` folder of its qa.verify skill: `<id>` for one the map has,
`new:<id>` for one the ticket adds. A `qa:` tag on an acceptance criterion
marks it for QA; `qa(<id>, ...):` binds it to some of those journeys, and a
bare tag binds it to all of them. Everything here is pure; the feeder reads
the map.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from lib.factory_md import is_repo_glob
from lib.feeder_gates import path_matches

JourneyCode = Literal[
    "features-unknown", "features-unbound", "features-exists", "features-no-verify", "qa-no-features"
]
Problem = tuple[JourneyCode, str]

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_GRAMMAR = "`[a-z0-9][a-z0-9-]{0,63}`"
_NEW = re.compile(r"new:", re.IGNORECASE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_VERIFY_LINE = re.compile(r"^- Verify skill: `(?P<verify>[^`\s]+)`$")
_BASE_LINE = re.compile(r"^- Base: `(?P<sha>[0-9a-f]{40,64})`$")
_JOURNEY_LINE = re.compile(rf"^- `(?P<new>new:)?(?P<id>{ID.pattern})`(?: \(.*\))?$")
_CHECK_LINE = re.compile(r"^- (?P<ac>ac-[1-9][0-9]*) \[(?P<ids>[^\]]+)\]:(?: (?P<text>.*))?$")
_AC_PREFIX = re.compile(r"^ac-[0-9]+\s*:\s*", re.IGNORECASE)
_QA_TAG = re.compile(r"^(?:qa\s*(?:\((?P<ids>[^)]*)\))?\s*:|\(qa\)|\[qa\])\s*", re.IGNORECASE)
_SOURCE_PATH_BULLET = re.compile(r"^\s*[-*+]\s+(?:`([^`]+)`|(\S+))\s*$")


@dataclass(frozen=True)
class DiffFile:
    path: str
    previous_path: str | None = None


@dataclass(frozen=True)
class FeatureJourney:
    id: str
    path: str
    source_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureMap:
    verify: str
    skill_dir: str
    journeys: tuple[FeatureJourney, ...]


@dataclass(frozen=True)
class SurfaceMatch:
    qa_paths: tuple[str, ...] = ()
    journeys: tuple[str, ...] = ()
    journey_files: tuple[str, ...] = ()
    source_path_journeys: tuple[str, ...] = ()
    associated_journeys: tuple[str, ...] = ()
    matched_paths: tuple[str, ...] = ()

    @property
    def matched(self) -> bool:
        return bool(self.qa_paths or self.journeys)

    def __bool__(self) -> bool:
        return self.matched


@dataclass(frozen=True)
class Journey:
    id: str
    new: bool = False


@dataclass(frozen=True)
class QaCriterion:
    text: str
    journeys: tuple[str, ...] = ()


@dataclass(frozen=True)
class QaCheck:
    ac: str
    journeys: tuple[str, ...]
    text: str


@dataclass(frozen=True)
class QaPlan:
    verify: str
    base_sha: str
    journeys: tuple[Journey, ...]
    checks: tuple[QaCheck, ...]

    def render(self) -> list[str]:
        lines = ["### QA journeys", f"- Verify skill: `{self.verify}`", f"- Base: `{self.base_sha}`"]
        lines += [
            f"- `new:{j.id}` (this PR adds `features/{j.id}.md` and its README row)" if j.new else f"- `{j.id}`"
            for j in self.journeys
        ]
        if self.checks:
            lines += ["", "### QA criteria"]
            lines += [f"- {c.ac} [{', '.join(c.journeys)}]: {c.text}".rstrip() for c in self.checks]
        return lines

    @classmethod
    def parse(cls, text: str | None) -> QaPlan | None:
        """The plan in a brief's `### QA journeys` and `### QA criteria` sections, else None.

        Fenced lines are skipped so a quoted ticket cannot forge a plan, and any line off
        the grammar makes the whole block None.
        """
        sections = _sections(_unfenced(text or ""))
        titles = [title for title, _ in sections]
        if "QA journeys" not in titles:
            return None
        at = titles.index("QA journeys")
        found = sections[at][1]
        following = sections[at + 1] if at + 1 < len(sections) else (None, [])
        if len(found) < 3:
            return None
        verify, base = _VERIFY_LINE.match(found[0]), _BASE_LINE.match(found[1])
        listed = [_JOURNEY_LINE.match(line) for line in found[2:]]
        checks = [_CHECK_LINE.match(line) for line in (following[1] if following[0] == "QA criteria" else [])]
        if verify is None or base is None or None in listed or None in checks:
            return None
        return cls(
            verify["verify"],
            base["sha"],
            tuple(Journey(m["id"], new=bool(m["new"])) for m in listed if m),
            tuple(
                QaCheck(m["ac"], tuple(i.strip() for i in m["ids"].split(",")), m["text"] or "")
                for m in checks
                if m
            ),
        )

    def edited(self, criteria: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
        """The first (ac, reason) where the criteria's qa tags no longer match this plan's checks, else None."""
        every = tuple(journey.id for journey in self.journeys)
        checks = {check.ac: check for check in self.checks}
        for ac, text in criteria:
            tag = qa_tag(text)
            check = checks.pop(ac, None)
            if (tag and (tag.journeys or every)) != (check and check.journeys):
                return ac, f"{ac}'s qa tag changed after the brief"
        for ac in checks:
            return ac, f"{ac} is not in the ticket any more"
        return None


def qa_plan(
    verify: str, base_sha: str, journeys: tuple[Journey, ...], criteria: Iterable[tuple[str, str]]
) -> QaPlan:
    every = tuple(journey.id for journey in journeys)
    checks = tuple(
        QaCheck(ac, tag.journeys or every, tag.text)
        for ac, item in criteria
        if (tag := qa_tag(item)) is not None
    )
    return QaPlan(verify, base_sha, journeys, checks)


def _unfenced(text: str) -> list[str]:
    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        mark = _FENCE.match(line)
        if fence is None and mark:
            fence = mark.group(1)
        elif fence is None:
            lines.append(line.rstrip())
        elif mark and mark.group(1)[0] == fence[0] and len(mark.group(1)) >= len(fence) and line.strip() == mark.group(1):
            fence = None
    return lines


def _sections(lines: list[str], prefix: str = "### ") -> list[tuple[str | None, list[str]]]:
    sections: list[tuple[str | None, list[str]]] = []
    for line in lines:
        if line.startswith("#"):
            sections.append((line[len(prefix):].strip() if line.startswith(prefix) else None, []))
        elif sections and line.strip():
            sections[-1][1].append(line)
    return sections


def _normalize_path(path: str) -> str:
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def diff_paths(files: Iterable[str | DiffFile]) -> tuple[str, ...]:
    found: list[str] = []
    for item in files:
        raw_paths = (item,) if isinstance(item, str) else (item.path, item.previous_path)
        for raw in raw_paths:
            if not raw:
                continue
            normalized = _normalize_path(raw)
            if normalized:
                found.append(normalized)
    return tuple(dict.fromkeys(found))


def parse_source_paths(text: str) -> tuple[str, ...]:
    found: list[str] = []
    for title, body in _sections(_unfenced(text), "## "):
        if title is None or title.casefold() != "source paths":
            continue
        for line in body:
            match = _SOURCE_PATH_BULLET.match(line)
            if match is None:
                continue
            raw = match.group(1) if match.group(1) is not None else match.group(2)
            item = _normalize_path(raw)
            if item and is_repo_glob(item.removesuffix("/")):
                found.append(item)
    return tuple(dict.fromkeys(found))


def read_feature_map(
    verify: str,
    skill_dir: str,
    dir_names: Iterable[str],
    read_text: Callable[[str], str],
) -> FeatureMap:
    base_dir = _normalize_path(skill_dir).rstrip("/")
    prefix = f"{base_dir}/features" if base_dir else "features"
    journeys: list[FeatureJourney] = []
    for journey_id in sorted(map_ids(dir_names)):
        path = f"{prefix}/{journey_id}.md"
        journeys.append(FeatureJourney(journey_id, path, parse_source_paths(read_text(path))))
    return FeatureMap(verify=verify, skill_dir=base_dir, journeys=tuple(journeys))


def load_feature_map(verify: str, skill_dir: str, files: Mapping[str, str]) -> FeatureMap:
    base_dir = _normalize_path(skill_dir).rstrip("/")
    features_prefix = f"{base_dir}/features/" if base_dir else "features/"
    by_path: dict[str, str] = {}
    dir_names: list[str] = []
    for key, text in files.items():
        norm = _normalize_path(key)
        if "/" not in norm:
            name = norm
        elif norm.startswith(features_prefix) and "/" not in norm[len(features_prefix):]:
            name = norm[len(features_prefix):]
        else:
            continue
        by_path[f"{features_prefix}{name}"] = text
        dir_names.append(name)
    return read_feature_map(verify, base_dir, dir_names, by_path.__getitem__)


def _associated_journeys(
    qa_plan: QaPlan | None,
    feature_map: FeatureMap | None,
    base_dir: str,
    paths: tuple[str, ...],
) -> set[str]:
    if qa_plan is None:
        return set()
    if feature_map is None:
        return {journey.id for journey in qa_plan.journeys if ID.fullmatch(journey.id)}
    if qa_plan.verify != feature_map.verify:
        return set()
    has_product_diff = not base_dir or any(
        path != base_dir and not path.startswith(f"{base_dir}/") for path in paths
    )
    if not has_product_diff:
        return set()
    known_ids = {journey.id for journey in feature_map.journeys}
    return {
        journey.id
        for journey in qa_plan.journeys
        if ID.fullmatch(journey.id) and (journey.new or journey.id in known_ids)
    }


def match_pr_surface(
    diff_files: Iterable[str | DiffFile],
    *,
    qa_paths: Iterable[str] = (),
    feature_map: FeatureMap | None = None,
    qa_plan: QaPlan | None = None,
) -> SurfaceMatch:
    paths = diff_paths(diff_files)
    if not paths:
        return SurfaceMatch()

    qa_patterns = tuple(qa_paths)
    matched_qa_paths: set[str] = set()
    journey_files: set[str] = set()
    source_path_journeys: set[str] = set()
    matched_paths: set[str] = set()

    if qa_patterns:
        for path in paths:
            if path_matches(qa_patterns, path):
                matched_qa_paths.add(path)
                matched_paths.add(path)

    base_dir = ""
    if feature_map is not None:
        base_dir = _normalize_path(feature_map.skill_dir).rstrip("/")
        features_prefix = f"{base_dir}/features/" if base_dir else "features/"
        for path in paths:
            if not path.startswith(features_prefix):
                continue
            rel = path[len(features_prefix):]
            if rel.endswith(".md") and "/" not in rel and ID.fullmatch(rel[:-3]):
                journey_files.add(rel[:-3])
                matched_paths.add(path)
        for journey in feature_map.journeys:
            if not journey.source_paths:
                continue
            for path in paths:
                if path_matches(journey.source_paths, path):
                    source_path_journeys.add(journey.id)
                    matched_paths.add(path)

    associated_journeys = _associated_journeys(qa_plan, feature_map, base_dir, paths)
    journeys = tuple(sorted(journey_files | source_path_journeys | associated_journeys))
    return SurfaceMatch(
        qa_paths=tuple(sorted(matched_qa_paths)),
        journeys=journeys,
        journey_files=tuple(sorted(journey_files)),
        source_path_journeys=tuple(sorted(source_path_journeys)),
        associated_journeys=tuple(sorted(associated_journeys)),
        matched_paths=tuple(sorted(matched_paths)),
    )


def parse_features(value: str | None) -> tuple[tuple[Journey, ...], tuple[str, ...]]:
    """The journeys a `Features:` value names, and the tokens that are not ids."""
    journeys: list[Journey] = []
    bad: list[str] = []
    for token in re.split(r"[\s,]+", (value or "").replace("`", "")):
        if not token or token.lower() == "none":
            continue
        new = _NEW.match(token)
        journey = Journey(token[new.end():], new=True) if new else Journey(token)
        if not ID.fullmatch(journey.id):
            if token not in bad:
                bad.append(token)
        elif journey not in journeys:
            journeys.append(journey)
    return tuple(journeys), tuple(bad)


def qa_tag(item: str) -> QaCriterion | None:
    """The qa tag opening item, read past a written `ac-<n>:` id; None when item has none."""
    item = item[written.end():] if (written := _AC_PREFIX.match(item)) else item
    tag = _QA_TAG.match(item)
    if tag is None:
        return None
    ids = (tag.group("ids") or "").replace("`", "").split(",")
    return QaCriterion(item[tag.end():].strip(), tuple(i.strip() for i in ids if i.strip()))


def _names(ids: Iterable[str]) -> str:
    return ", ".join(f"`{i}`" for i in ids)


def problems(
    journeys: tuple[Journey, ...], bad: tuple[str, ...], qa_criteria: tuple[QaCriterion, ...]
) -> list[Problem]:
    """What is wrong with the journeys and qa criteria as the body states them."""
    found: list[Problem] = []
    if bad:
        found.append(("features-unknown", f"`Features:` names {_names(bad)}, not ids of the form {_GRAMMAR}"))
    listed = {journey.id for journey in journeys}
    bound = dict.fromkeys(i for criterion in qa_criteria for i in criterion.journeys)
    if qa_criteria and not journeys:
        found.append(("qa-no-features", "qa criteria but no `Features:` line naming the journeys QA drives"))
    elif unbound := [i for i in bound if i not in listed]:
        found.append((
            "features-unbound",
            f"a qa criterion names {_names(unbound)}, which the `Features:` line does not list",
        ))
    return found


def skill_dir(paths: Iterable[str], verify: str) -> str | None:
    tail = f"/{verify}/SKILL.md"
    found = min((path for path in paths if path.endswith(tail)), default=None)
    return None if found is None else found.removesuffix("/SKILL.md")


def map_ids(names: Iterable[str]) -> frozenset[str]:
    return frozenset(
        name[:-3] for name in names if name.endswith(".md") and ID.fullmatch(name[:-3])
    )


NO_VERIFY: Problem = (
    "features-no-verify",
    "`Features:` names journeys but factory.md sets no `qa.verify` skill to hold the feature map",
)


def map_problems(journeys: tuple[Journey, ...], ids: frozenset[str]) -> list[Problem]:
    found: list[Problem] = []
    unknown = [journey.id for journey in journeys if not journey.new and journey.id not in ids]
    if unknown:
        found.append((
            "features-unknown",
            f"the feature map has no {_names(unknown)} (write `new:<id>` for a journey this ticket adds)",
        ))
    exists = [journey.id for journey in journeys if journey.new and journey.id in ids]
    if exists:
        found.append(("features-exists", f"`new:` {_names(exists)} is already in the feature map"))
    return found
