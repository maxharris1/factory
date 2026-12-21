"""The live scenarios QA drives, from the brief's journeys or a builder's section.

Pure functions: the caller passes only comments it already trusts, and this
decides nothing about trust. When the canonical brief carries a QA plan
(`### QA journeys`, lib.journeys), the scenarios come from it alone, one per
`### QA criteria` line, and no plan or ready comment is read. A scenario
that drives a journey new in the pull request is in `new`, never in
`regression`, so it is never compared against base. Each plan scenario
carries its check's journey ids in order with their new status; a check
naming a journey the plan does not list carries none, as does every
scenario from a builder's section. When the issue's
criteria are given and a `qa` tag no longer matches the brief's check, or a
check's ac id is gone, the result is an `EditedTag` naming the first such
ac id.

Without a plan in the brief, the scenarios come from the newest `kind=plan`
comment with a non-empty `## Verify, live` section. When no plan has one,
they come from the newest `kind=ready` comment with one, so a merge-only
ready that drops the section keeps the earlier ready's. The newest section
that is invalid is returned as invalid; neither an older section nor a ready
replaces it.

From 2026-12-15T00:00Z (LIVE_SECTION_CUTOFF) QA journeys come from the
ticket's `Features:` line and `qa:` criteria. A plan or ready posted at or
after the cutoff with a `## Verify, live` heading, even an empty section,
reads as having no section, so a later plan falls back to an earlier ready.

The section starts at the first line that is exactly `## Verify, live`
(trailing spaces allowed) outside a ``` or ~~~ code fence, and runs to the
next level 1 or 2 ATX heading outside a fence, or the end. In it, a line
starting `- ` opens an entry, an indented line continues the current one,
and a blank line is skipped. Any other line makes the section invalid at
that line. An entry's text is its lines stripped and joined with one space,
and is one of:

- `- qa-<n> (ac-<n>): <steps> Pass: <test> Saves: <list>`. `Pass:` is
  required; `Saves:` is optional, and its list is split on commas without a
  trailing period. The pack is the id after the word `pack` in the steps.
  A repeated `qa-<n>` makes the section invalid at the repeat.
- `- Regression lane: <text>`, naming the `qa-<n>` ids to rerun on base.
- `- Not live: <text>`, listing `ac-<n> (<reason>)` pairs. A reason may hold
  balanced parentheses; any text outside the pairs, beyond one `.`, `,` or
  `;` after each, makes the section invalid.

Any other entry makes the section invalid at its first line. A text with no
section reads as no scenarios.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace

from lib.brief.common import LIVE_SECTION_CUTOFF
from lib.dispatch.constants import _FENCE_OPEN
from lib.dispatcher import Comment, _comment_order
from lib.evidence.criteria import Criterion
from lib.handoff import HandoffError, parse_comment
from lib.journeys import Journey, QaCheck, QaPlan

HEADING = "## Verify, live"
SOURCE_KINDS = ("plan", "ready")

_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*$")
_SECTION_END = re.compile(r"^ {0,3}#{1,2}(?:[ \t]|$)")
_PACK = re.compile(r"\bpack ([A-Za-z0-9][\w-]*)")
_QA_ID = re.compile(r"\bqa-[1-9][0-9]*\b")
_NOT_LIVE_PAIR = re.compile(r"(ac-[1-9][0-9]*) \(")
_NOT_LIVE_GAP = re.compile(r"[.,;]?(?:\s+|$)")
_NOT_A_PAIR = "not an ac-<n> (<reason>) pair"
_UNKNOWN_ENTRY = "not a scenario, regression lane or not-live entry"
_STRAY_LINE = "not a `- ` entry or an indented line continuing one"


@dataclass(frozen=True)
class Scenario:
    id: str
    criterion: str
    steps: str
    passes: str
    pack: str | None
    saves: tuple[str, ...]
    journeys: tuple[Journey, ...] = ()


@dataclass(frozen=True)
class NotLive:
    criterion: str
    reason: str


@dataclass(frozen=True)
class LiveScenarios:
    scenarios: tuple[Scenario, ...] = ()
    regression: tuple[str, ...] = ()
    new: tuple[str, ...] = ()
    not_live: tuple[NotLive, ...] = ()
    source_url: str | None = None


@dataclass(frozen=True)
class InvalidSection:
    line: int
    text: str
    reason: str
    source_url: str | None = None


@dataclass(frozen=True)
class EditedTag:
    criterion: str
    reason: str
    source_url: str | None = None


@dataclass(frozen=True)
class _Entry:
    line: int
    first: str
    text: str


def _scenario(match: re.Match[str]) -> LiveScenarios | str:
    id, criterion, rest = match.groups()
    steps, has_pass, after = rest.partition("Pass:")
    if not has_pass:
        return f"{id} has no Pass: line"
    steps = steps.strip()
    passes, _, saves = after.partition("Saves:")
    pack = _PACK.search(steps)
    return LiveScenarios(
        scenarios=(
            Scenario(
                id=id,
                criterion=criterion,
                steps=steps,
                passes=passes.strip(),
                pack=pack.group(1) if pack else None,
                saves=tuple(item.strip() for item in saves.strip().removesuffix(".").split(",") if item.strip()),
            ),
        )
    )


def _regression(match: re.Match[str]) -> LiveScenarios | str:
    return LiveScenarios(regression=tuple(_QA_ID.findall(match.group(1))))


def _not_live(match: re.Match[str]) -> LiveScenarios | str:
    body = match.group(1).strip()
    if not body:
        return f"{_NOT_A_PAIR}: nothing after Not live:"
    pairs: list[NotLive] = []
    at = 0
    while at < len(body):
        pair = _NOT_LIVE_PAIR.match(body, at)
        if pair is None:
            return f"{_NOT_A_PAIR}: {body[at:]}"
        depth = 0
        for close in range(pair.end() - 1, len(body)):
            depth += {"(": 1, ")": -1}.get(body[close], 0)
            if depth == 0:
                break
        else:
            return f"unclosed ( in {body[at:]}"
        pairs.append(NotLive(pair.group(1), body[pair.end() : close]))
        gap = _NOT_LIVE_GAP.match(body, close + 1)
        if gap is None:
            return f"{_NOT_A_PAIR}: {body[close + 1 :]}"
        at = gap.end()
    return LiveScenarios(not_live=tuple(pairs))


_SHAPES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], LiveScenarios | str]], ...] = (
    (re.compile(r"- (qa-[1-9][0-9]*) \((ac-[1-9][0-9]*)\):(.*)"), _scenario),
    (re.compile(r"- Regression lane:(.*)"), _regression),
    (re.compile(r"- Not live:(.*)"), _not_live),
)


def _parse_live(body: str) -> LiveScenarios | InvalidSection:
    """The `## Verify, live` section of one text. See the module doc."""
    found = LiveScenarios()
    for entry in _entries(_section(body.splitlines()) or []):
        if isinstance(entry, InvalidSection):
            return entry
        part: LiveScenarios | str = _UNKNOWN_ENTRY
        for pattern, handler in _SHAPES:
            match = pattern.fullmatch(entry.text)
            if match is not None:
                part = handler(match)
                break
        if isinstance(part, str):
            return InvalidSection(entry.line, entry.first, part)
        seen = {scenario.id for scenario in found.scenarios}
        repeated = [scenario.id for scenario in part.scenarios if scenario.id in seen]
        if repeated:
            return InvalidSection(entry.line, entry.first, f"duplicate id {repeated[0]}")
        found = LiveScenarios(
            scenarios=found.scenarios + part.scenarios,
            regression=found.regression + part.regression,
            not_live=found.not_live + part.not_live,
        )
    return found


def live_section_refusal(body: str, created_at: float) -> str | None:
    """Why a plan or ready posted at `created_at` may not carry a live section; None when it may."""
    if created_at < LIVE_SECTION_CUTOFF.timestamp() or _section(body.splitlines()) is None:
        return None
    return (
        f"has a `{HEADING}` section, refused since 2026-12-15: QA journeys now come from the "
        "ticket's `Features:` line and `qa:` criteria (docs/decisions/204-intake-template.md)"
    )


def live_section_problem(body: str, created_at: float) -> str | None:
    """Why a plan or ready's live section is refused or does not parse; None when it is fine."""
    refusal = live_section_refusal(body, created_at)
    if refusal is not None:
        return refusal
    found = _parse_live(body)
    if isinstance(found, InvalidSection):
        return f"has a `{HEADING}` section QA cannot read, at line {found.line} `{found.text.strip()}`: {found.reason}"
    return None


def qa_scenarios(
    brief: Comment | None,
    criteria: Sequence[Criterion] | None,
    comments: Sequence[Comment],
) -> LiveScenarios | InvalidSection | EditedTag:
    """The brief's QA plan when it has one, else the builder's section. See the module doc."""
    plan = QaPlan.parse(brief.body) if brief is not None else None
    if brief is None or plan is None:
        return _live_scenarios(comments)
    edited = plan.edited((c.id, c.text) for c in criteria) if criteria is not None else None
    return replace(EditedTag(*edited) if edited else from_plan(plan), source_url=brief.url)


def from_plan(plan: QaPlan) -> LiveScenarios:
    """One scenario per qa check; a check that drives a new journey is in `new`, not base regression."""
    new = {journey.id for journey in plan.journeys if journey.new}
    scenarios = tuple(
        Scenario(f"qa-{n}", check.ac, _steps(plan, check, new), check.text, None, (), _bound(plan, check, new))
        for n, check in enumerate(plan.checks, start=1)
    )
    fresh = {scenario.id for scenario, check in zip(scenarios, plan.checks) if new & set(check.journeys)}
    return LiveScenarios(
        scenarios=scenarios,
        regression=tuple(scenario.id for scenario in scenarios if scenario.id not in fresh),
        new=tuple(scenario.id for scenario in scenarios if scenario.id in fresh),
    )


def _bound(plan: QaPlan, check: QaCheck, new: set[str]) -> tuple[Journey, ...]:
    listed = {journey.id for journey in plan.journeys}
    if not all(journey in listed for journey in check.journeys):
        return ()
    return tuple(Journey(journey, new=journey in new) for journey in dict.fromkeys(check.journeys))


def _steps(plan: QaPlan, check: QaCheck, new: set[str]) -> str:
    names = ", ".join(f"`{journey}`" for journey in check.journeys)
    noun = "journey" if len(check.journeys) == 1 else "journeys"
    steps = [
        f"Follow {noun} {names} in the features/ folder beside the verify skill `{plan.verify}`'s "
        f"SKILL.md at the commit under test, and check the app meets {check.ac}."
    ]
    steps += [
        f"`features/{journey}.md` is new in this pull request. If your clone has no such file, "
        "do not drive this scenario: mark it failed with cause `product`."
        for journey in check.journeys
        if journey in new
    ]
    return " ".join(steps)


def _live_scenarios(comments: Sequence[Comment]) -> LiveScenarios | InvalidSection:
    """The newest plan section, else the newest ready section. See the module doc."""
    by_kind: dict[str, list[Comment]] = {kind: [] for kind in SOURCE_KINDS}
    for comment in sorted(comments, key=_comment_order, reverse=True):
        try:
            kind = parse_comment(comment.body).as_dict()["kind"]
        except HandoffError:
            continue
        if kind in by_kind:
            by_kind[kind].append(comment)
    for kind in SOURCE_KINDS:
        for comment in by_kind[kind]:
            if live_section_refusal(comment.body, comment.created_at) is not None:
                continue
            found = _parse_live(comment.body)
            if found != LiveScenarios():
                return replace(found, source_url=comment.url)
    return LiveScenarios()


def _section(lines: list[str]) -> list[tuple[int, str]] | None:
    section: list[tuple[int, str]] | None = None
    fence: str | None = None
    for number, line in enumerate(lines, start=1):
        outside = fence is None
        fence = _fence_after(fence, line)
        if section is not None:
            if outside and _SECTION_END.match(line):
                return section
            section.append((number, line))
        elif outside and line.rstrip() == HEADING:
            section = []
    return section


def _fence_after(fence: str | None, line: str) -> str | None:
    if fence is None:
        opened = _FENCE_OPEN.match(line)
        return opened.group(1) if opened else None
    closed = _FENCE_CLOSE.match(line)
    if closed and closed.group(1)[0] == fence[0] and len(closed.group(1)) >= len(fence):
        return None
    return fence


def _entries(section: list[tuple[int, str]]) -> Iterator[_Entry | InvalidSection]:
    current: list[tuple[int, str]] = []
    for number, line in section:
        if not line.strip():
            continue
        if line.startswith("- "):
            if current:
                yield _entry(current)
            current = [(number, line)]
        elif line[0] in " \t" and current:
            current.append((number, line))
        else:
            if current:
                yield _entry(current)
            yield InvalidSection(number, line, _STRAY_LINE)
            return
    if current:
        yield _entry(current)


def _entry(lines: list[tuple[int, str]]) -> _Entry:
    return _Entry(lines[0][0], lines[0][1], " ".join(line.strip() for _, line in lines))
