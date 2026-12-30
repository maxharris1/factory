"""Follow-up findings (issue #259). Pure text and policy, no I/O.

From factory.md review.followup_from_round on, a reviewer tags a variant of
an already-raised rule `[follow-up]` instead of `[blocking]`. The brief and
the poller both ask followups_active, so they cannot disagree on the round.
The poller groups a trusted verdict's `[follow-up]` items on one issue per PR.
The first verdict files it (followup_issue). Later verdicts add
a comment to it while it stays open, lacks the intake label, and has not been
auto-closed by the weekly 14-day stale follow-up sweep (followup_addition),
and each verdict links it from the PR (link_comment). Each write carries
a hidden marker keyed on the verdict comment id, so a retry after a crash
finds the earlier write instead of repeating it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from markdown_it import MarkdownIt

from lib.feeder_gates import (
    FILE_PATH,
    Ref,
    _code_lines,
    github_ref,
    matches_at_or_under,
    parse_gate_lines,
    path_globs,
    path_matches,
    path_tokens,
    unbolded,
    unfenced_lines,
)
from lib.handoff import plan_estimate, plan_estimate_text
from lib.journeys import Journey, qa_tag
from lib.markdown_fences import non_fenced_lines

ISSUE_BODY_LIMIT = 65536
FOLLOWUP_STALE_SECONDS = 14 * 24 * 60 * 60
FOLLOWUP_SWEEP_SECONDS = 7 * 24 * 60 * 60
FOLLOWUP_SWEEP_RETRY_BASE_SECONDS = 15 * 60
FOLLOWUP_SWEEP_RETRY_MAX_SECONDS = 6 * 60 * 60
FOLLOWUP_AUTO_CLOSE_NOTICE = (
    "Closed under the 14-day untouched follow-up policy. "
    "Reopen this issue and add `factory:ready` to put it back in the queue."
)
FOLLOWUP_TITLE_PATTERN = re.compile(r"^Follow-ups from #([1-9][0-9]*) r[1-9][0-9]*$")
FOLLOWUP_URGENT_LABELS = frozenset({"urgent", "priority:urgent"})
DEFAULT_FOLLOWUP_INTAKE_LABEL = "factory:ready"
_SPLIT_FROM = re.compile(r"^Split from #(\d{1,18})\b")
_FOLLOWUP_OF = re.compile(r"^Follow-up of #([1-9]\d{0,17})\b")
_PARKED_ON = re.compile(r"\bparked on #([1-9]\d{0,17})\b", re.IGNORECASE)
_FOLLOWUP_MARKER = re.compile(r"<!-- orch-followup verdict=\S+ -->")
_SPLIT_LINK = re.compile(r"<!-- orch-split-link plan=\S+ -->")
_SPLIT_INTO = re.compile(r"^\W{0,4}Split into #(\d+)\b", re.IGNORECASE)
_MARKDOWN = MarkdownIt("commonmark")
_LEADING_TAG = re.compile(r"\s*([0-9]+)[.)]\s+\[follow-up\]", re.IGNORECASE)
_FINDING_ID = re.compile(r"[*_`]*(f-[1-9][0-9]*)\b", re.IGNORECASE)
_CUT_NOTE = "Some findings were cut to fit GitHub's issue size limit; the verdict has them all."
_CITED_FILE = re.compile(
    r"(?<![\w/.:@-])(?=[\w./@-]*[A-Za-z])(?:[\w.@-]+/)+[\w.@-]*[\w-](?![\w/@-]|#\d)|"
    r"(?<![\w/.:@-])\.[A-Za-z](?:[\w.-]*[\w-])?(?![\w/@-]|#\d)|" + FILE_PATH.pattern
)


def maintenance_brief(pass_id: str, repo: str, base: str, revision: str, skill_dir: str) -> str:
    marker = f"<!-- orch-upkeep pass={pass_id} -->"
    complete = f"orch qa upkeep-complete {pass_id}"
    return (
        f"Verification maintenance pass {pass_id} for {repo}, base {base} at {revision}.\n"
        f"First run `orch qa upkeep-show {pass_id}`. If it has a saved result, stop. "
        f"Search open and closed PRs in {repo} for the exact body marker `{marker}`. "
        "If found, submit that PR's report and number, then stop.\n"
        f"Run `maintain-verification-skill` in `{skill_dir}` for source review and live verification. "
        f"Edit only files inside `{skill_dir}`. Leave product code untouched. "
        "Focus on changed behavior and fixture drift; add no journeys or coverage.\n"
        f"Before correcting a stale journey, confirm the drift: rerun its steps at {revision}, "
        "find the product or fixture change that explains the difference, and rerun the corrected steps. "
        "Record in the report the journey, step, expected and observed behavior, and that change.\n"
        "For a product regression, preserve the documented expectation and report the journey, "
        "reproduction steps, expected and observed behavior, and concrete evidence for separate triage. "
        "Never rewrite a journey to pass over a product regression.\n"
        f"For skill corrections, open one PR in {repo} from `verify-upkeep/{pass_id}` "
        f"against {base} with `{marker}` in its body. "
        "Use clean when verification passes without edits. "
        "Use blocked if you cannot verify or you found a product regression. "
        "Submit the command for your result with your evidence and correction PR number.\n"
        f"{complete} --result clean --report '...'\n"
        f"{complete} --result blocked --report '...'\n"
        f"{complete} --result changed --report '...' --correction-pr NUMBER"
    )


def followups_active(followup_from: int | None, round_number: int | None) -> bool:
    if followup_from is None or round_number is None:
        return False
    return round_number >= followup_from


def followup_start(followup_from: int | None, block_on: str, mode: str | None = None) -> int | None:
    return 1 if mode == "bootstrap" or block_on == "user-impact" else followup_from


def followup_findings(body: str) -> tuple[str, ...]:
    text = re.sub(r"\r\n?", "\n", body or "")
    lines = text.split("\n")
    found: list[str] = []
    for token in _MARKDOWN.parse(text):
        if token.type != "list_item_open" or token.level != 1 or token.markup not in (".", ")"):
            continue
        start, end = token.map
        item = lines[start:end]
        if not _LEADING_TAG.match(item[0]):
            continue
        while not item[-1].strip():
            item.pop()
        found.append("\n".join(item))
    return tuple(found)


def followup_marker(comment_id: str) -> str:
    return f"<!-- orch-followup verdict={comment_id} -->"


def link_marker(comment_id: str) -> str:
    return f"<!-- orch-followup-link verdict={comment_id} -->"


_AUTO_CLOSE_NOTICE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
AUTO_CLOSE_PREFLIGHT_NOTICE_ID = str(2**64 - 1)
AUTO_CLOSE_BODY_MARKER_PATTERN = re.compile(
    r"^<!-- orch-followup-autoclosed repo=([^\s]+) issue=([1-9][0-9]*) notice=([A-Za-z0-9_.-]+) -->$"
)


class AutoCloseBodyLimitError(ValueError):
    """Raised when stamping an auto-close marker would exceed GitHub's issue body limit."""


def auto_close_marker(repo: str, issue_number: int) -> str:
    return f"<!-- orch-followup-autoclose repo={repo.lower()} issue={issue_number} -->"


def auto_close_body_marker(repo: str, issue_number: int, notice_comment_id: str) -> str:
    if (
        not isinstance(notice_comment_id, str)
        or _AUTO_CLOSE_NOTICE_ID.fullmatch(notice_comment_id) is None
    ):
        raise ValueError(f"invalid auto-close notice comment id: {notice_comment_id!r}")
    return (
        f"<!-- orch-followup-autoclosed repo={repo.lower()} "
        f"issue={issue_number} notice={notice_comment_id} -->"
    )


def auto_close_body_notice_ids(
    body: str | None, repo: str, issue_number: int
) -> tuple[str, ...]:
    expected_repo = repo.lower()
    found: list[str] = []
    for line in (body or "").splitlines():
        match = AUTO_CLOSE_BODY_MARKER_PATTERN.fullmatch(line.strip())
        if (
            match is not None
            and match.group(1) == expected_repo
            and int(match.group(2)) == issue_number
        ):
            found.append(match.group(3))
    return tuple(dict.fromkeys(found))


def has_auto_close_body_marker(body: str | None, repo: str, issue_number: int) -> bool:
    return bool(auto_close_body_notice_ids(body, repo, issue_number))


def with_auto_close_body_marker(
    body: str, repo: str, issue_number: int, notice_comment_id: str
) -> str:
    marker = auto_close_body_marker(repo, issue_number, notice_comment_id)
    if has_marker(body, marker):
        return body
    candidate = f"{body}\n\n{marker}" if body else marker
    if len(candidate) <= ISSUE_BODY_LIMIT:
        return candidate
    raise AutoCloseBodyLimitError(
        f"issue body has no room for auto-close marker within {ISSUE_BODY_LIMIT} characters"
    )


def can_fit_auto_close_body_marker(
    body: str, repo: str, issue_number: int, notice_comment_id: str | None = None
) -> bool:
    if notice_comment_id is None:
        marker = auto_close_body_marker(repo, issue_number, AUTO_CLOSE_PREFLIGHT_NOTICE_ID)
        candidate = f"{body}\n\n{marker}" if body else marker
        return len(candidate) <= ISSUE_BODY_LIMIT
    try:
        with_auto_close_body_marker(body, repo, issue_number, notice_comment_id)
    except AutoCloseBodyLimitError:
        return False
    return True


def auto_close_comment(repo: str, issue_number: int) -> str:
    return f"{FOLLOWUP_AUTO_CLOSE_NOTICE}\n\n{auto_close_marker(repo, issue_number)}"


def sweep_retry_backoff_seconds(failures: int) -> float:
    exponent = max(failures - 1, 0)
    return float(
        min(
            FOLLOWUP_SWEEP_RETRY_BASE_SECONDS * (2**exponent),
            FOLLOWUP_SWEEP_RETRY_MAX_SECONDS,
        )
    )


def followup_issue(
    repo: str,
    pr: int,
    round_number: int,
    verdict_url: str,
    comment_id: str,
    findings: tuple[str, ...],
    risk: str,
) -> tuple[str, str]:
    title = f"Follow-ups from #{pr} r{round_number}"
    files = dict.fromkeys(match.group(0) for finding in findings for match in _CITED_FILE.finditer(finding))
    touches = f"Touches: {', '.join(files)}\n" if files else ""
    head = (
        f"Follow-up findings from the round {round_number} review verdict on "
        f"{repo}#{pr}: {verdict_url}\nBlocked by: #{pr}\n\n"
        f"Plan first: no\nDepends on: #{pr}\nRisk: {risk}\nConflicts with: none\n{touches}\n"
    )
    return title, _with_findings(head, findings, comment_id)


def followup_addition(
    repo: str,
    pr: int,
    round_number: int,
    verdict_url: str,
    comment_id: str,
    findings: tuple[str, ...],
) -> str:
    head = (
        f"Follow-up findings from the round {round_number} review verdict on "
        f"{repo}#{pr}: {verdict_url}\n\n"
    )
    return _with_findings(head, findings, comment_id)


def _followup_entries(findings: tuple[str, ...]) -> str:
    entries: dict[str, str] = {}
    for finding in findings:
        tag = _LEADING_TAG.match(finding)
        text = (finding[tag.end():] if tag else finding).strip()
        if text in entries:
            continue
        finding_id = _FINDING_ID.match(text)
        number = tag.group(1) if tag else len(entries) + 1
        ref = finding_id.group(1) if finding_id else f"item {number}"
        entries[text] = (
            f"- Reproduce {ref} with one focused check. If confirmed, fix it and verify the expected result "
            f"with the same input.\n\n{_defuse_gate_lines(finding)}"
        )
    return "\n\n".join(entries.values())


def _with_findings(head: str, findings: tuple[str, ...], comment_id: str) -> str:
    head += (
        "Record what happened and who was affected. If the evidence is insufficient, "
        "mark the observation unverified and report what you checked.\n\n"
        "## Acceptance criteria\n\n"
    )
    marker = followup_marker(comment_id)
    content = _followup_entries(findings)
    room = ISSUE_BODY_LIMIT - len(head) - len(marker) - 2
    if len(content) > room:
        room -= len(_CUT_NOTE) + 2
        boundary = "\n\n- "
        cut = content.rfind(boundary, 0, room + len(boundary))
        content = content[: cut if cut > 0 else room].rstrip() + "\n\n" + _CUT_NOTE
    return f"{head}{content}\n\n{marker}"


def link_comment(comment_id: str, issue_number: int, round_number: int) -> str:
    return (
        f"Follow-ups from review round {round_number} are parked on "
        f"#{issue_number}; they do not block this PR.\n\n{link_marker(comment_id)}"
    )


def has_marker(body: str | None, marker: str) -> bool:
    return any(line.strip() == marker for line in (body or "").splitlines())


def _defuse_gate_lines(text: str) -> str:
    return "\n".join(f"> {line}" if line.strip() else ">" for line in text.splitlines())


SPLIT_LIMIT = 4_000
SLICE_SECTIONS = ("Design & UX Specification", "Behavioral Contracts & Invariants", "Context & Anchors")
PROMISE_SECTIONS = ("Why", "What to build", "Parent goal")
PROMISE_LIMIT = 3_000
_PARSED_HEADING = re.compile(
    r"(?:\*\*|__)?(?:acceptance\s+criteria|goal|assumed\s+environment|out\s+of\s+scope)(?:\*\*|__)?:?", re.IGNORECASE
)
_ALSO_GOAL = ", and the Goal above"
_PARENT_GOAL = re.compile(r"From #(?P<source>\d+) \((?P<label>[^()\n]+)\):\n\n(?P<quote>(?:> .*|>)(?:\n(?:> .*|>))*)")
INHERITED_LIMIT = 9_000
SPLIT_DEPENDS_WORST = 9_999_999
"""The largest `Depends on:` issue a slice is sized for, so its sections do not depend on the numbers filed."""
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*(?:(?<=\s)#+\s*)?$")
_SPLIT_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?(.*?)\s*$")
_SPLIT_CRITERION = re.compile(r"ac-\w+:", re.IGNORECASE)
_SPLIT_FIELD = re.compile(
    r"^(?:estimate:|(?:\*\*)?(?:risk|goal|touches):|(?:\*\*|__)?depends\s+on(?:\*\*|__)?\s*:"
    r"|(?:(?:\*\*|__)\s*)?design\s+ref\s*(?:\*\*|__)?\s*:)",
    re.IGNORECASE,
)
_SPLIT_SCOPE = re.compile(r"^(?:scope:\s*(.*)|#+\s+scope:?)$", re.IGNORECASE)
_SPLIT_RISK = re.compile(r"^(?:[-*+]\s+)?(?:\*\*)?risk:(?:\*\*)?\s*(\S*?)\.?$", re.IGNORECASE)
_SPLIT_DESIGN_REF = re.compile(
    r"^(?:[-*+]\s+)?(?:(?P<open>\*\*|__)\s*)?design\s+ref\s*(?P<close>\*\*|__)?\s*:"
    r"(?(open)(?(close)|(?P<late>(?P=open))?))\s*(?P<inner>\*\*|__)?(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
_SPLIT_GOAL = re.compile(r"^(?:[-*+]\s+)?(?:\*\*)?goal:(?:\*\*)?\s*(.*?)\s*$", re.IGNORECASE)
_SPLIT_TOUCHES = re.compile(r"^(?:[-*+]\s+)?(?:\*\*)?touches:", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.;](?=\s|$)|\n")
_LIST_JOINERS = frozenset({"and", "or", "&"})
_ANCHOR_REACH = 3
_MARKER_LINKS = frozenset(
    {"a", "an", "the", "this", "that", "for", "of", "in", "on", "to", "by", "with", "from", "at", "as", "is", "are",
     "and", "or", "&", "file", "files", "input", "inputs", "source", "sources"}
)
_SPLIT_DEPENDS = re.compile(r"\bdepends\s+on:\s*(.*?)\s*\.?\s*$", re.IGNORECASE)
_SPLIT_REFS = re.compile(r"(?:parts?\s*)?\d+(?:\s*(?:,|and|&)\s*(?:parts?\s*)?\d+)*", re.IGNORECASE)
_DESIGN_REF_URL = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+;=%-]+$")
_DESIGN_REF_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}$")


@dataclass(frozen=True)
class SplitPart:
    title: str
    criteria: tuple[str, ...]
    estimate: int | None
    depends: tuple[int, ...] | None
    risk: str | None = None
    scope: str = ""
    design_refs: tuple[str, ...] | None = None
    goal: str | None = None
    touches: tuple[str, ...] | None = None
    sections: tuple[tuple[str, str], ...] = ()


def _heading_key(text: str) -> str:
    return " ".join(text.split()).casefold()


def slice_sections(
    text: str, headings: tuple[str, ...] = SLICE_SECTIONS + PROMISE_SECTIONS
) -> tuple[tuple[str, str], ...]:
    """Each of `headings` the text has, with its body as written; a section ends at
    the next heading of its depth or shallower, and headings inside code never count.
    A spec, criteria or exclusion section nested in a promise section is cut from the
    promise, and a spec section there is still found as its own."""
    keys = {_heading_key(heading): heading for heading in headings}
    lines = re.sub(r"\r\n?", "\n", text or "").split("\n")
    code = _code_lines("\n".join(lines))
    found: dict[str, str] = {}
    outer: tuple[str, int, list[str]] | None = None
    cuts: list[tuple[str | None, int, list[str]]] = []

    def close(section: tuple[str | None, int, list[str]]) -> None:
        if section[0] is not None:
            found.setdefault(section[0], "\n".join(section[2]).strip("\n").rstrip())

    for index, line in enumerate(lines):
        match = None if index in code else HEADING.match(line.strip())
        if match is not None:
            level, key = len(match.group(1)), _heading_key(match.group(2))
            while cuts and level <= cuts[-1][1]:
                close(cuts.pop())
            if outer is not None and level <= outer[1]:
                close(outer)
                outer = None
            if outer is None and (heading := keys.get(key)):
                outer = (heading, level, [])
                continue
            if outer is not None and outer[0] in PROMISE_SECTIONS and not any(cut[0] for cut in cuts):
                spec = keys.get(key) if keys.get(key) in SLICE_SECTIONS else None
                if spec or (not cuts and 2 <= level <= 4 and _PARSED_HEADING.fullmatch(match.group(2))):
                    cuts.append((spec, level, []))
                    continue
        if cuts:
            cuts[-1][2].append(line)
        elif outer is not None:
            outer[2].append(line)
    for section in (*reversed(cuts), outer):
        if section is not None:
            close(section)
    return tuple((heading, found[heading]) for heading in headings if found.get(heading))


BREAKDOWN_KEYS = ("production", "tests", "fixtures", "docs")
_BREAKDOWN_WORD = re.compile(rf"({'|'.join(BREAKDOWN_KEYS)})=(0|[1-9][0-9]{{0,8}})")


@dataclass(frozen=True)
class Breakdown:
    counts: tuple[tuple[str, int], ...]
    problem: str | None = None

    @property
    def total(self) -> int:
        return sum(count for _, count in self.counts)


def plan_breakdown(plan_text: str) -> Breakdown:
    """The estimate by BREAKDOWN_KEYS, from the Breakdown: line under the plan's
    own Estimate:, <key>=<n> words, each key at most once, that sum to plan_estimate.
    fixtures includes snapshots; docs includes every other line. No size check uses it."""
    label, _, words = _line_under_own_estimate(plan_text).partition(":")
    if label != "Breakdown":
        return Breakdown((), "none given")
    found: dict[str, int] = {}
    for word in words.split():
        match = _BREAKDOWN_WORD.fullmatch(word)
        if match is None or match.group(1) in found:
            return Breakdown((), "malformed")
        found[match.group(1)] = int(match.group(2))
    if not found:
        return Breakdown((), "malformed")
    breakdown = Breakdown(tuple((key, found[key]) for key in BREAKDOWN_KEYS if key in found))
    return breakdown if breakdown.total == plan_estimate(plan_text) else replace(breakdown, problem="inconsistent")


def _line_under_own_estimate(plan_text: str) -> str:
    """Past blank and Deletions: lines. Code blocks and the proposed split are not the plan's own."""
    lines = list(unfenced_lines(plan_text))
    bounds = split_bounds(lines)
    own = iter([line.strip() for line in lines[: bounds[0] if bounds else None]])
    next((line for line in own if plan_estimate_text(line) is not None), None)
    return next((line for line in own if line and not line.startswith("Deletions:")), "")


def split_bounds(lines: list[str]) -> tuple[int, int] | None:
    start, level = -1, 0
    for index, line in enumerate(lines):
        heading = HEADING.match(line.strip())
        if level and heading and len(heading.group(1)) <= level:
            return start, index
        if not level and heading and heading.group(2).lower() == "proposed split":
            start, level = index, len(heading.group(1))
    return None if start < 0 else (start, len(lines))


def _split_section(lines: Iterable[str]) -> list[str]:
    lines = list(lines)
    bounds = split_bounds(lines)
    return [] if bounds is None else lines[bounds[0]:bounds[1]]


def proposed_split(plan_text: str) -> str:
    section = _split_section(plan_text.splitlines())
    if not section:
        return "no split proposed"
    return _bounded_split_text(section)


def _bounded_split_text(section: list[str]) -> str:
    text = "\n".join(section).strip()
    if len(text) > SPLIT_LIMIT:
        return f"{text[:SPLIT_LIMIT]}\n[cut at {SPLIT_LIMIT} characters; read the rest in the plan]"
    return text


def split_parts(plan_text: str) -> tuple[SplitPart, ...]:
    raw = re.sub(r"\r\n?", "\n", plan_text or "").split("\n")
    code = _code_lines("\n".join(raw))
    unfenced = [(index, line) for index, line in enumerate(raw) if index not in code]
    bounds = split_bounds([line for _, line in unfenced])
    if bounds is None:
        return ()
    section = unfenced[bounds[0]:bounds[1]]
    end = unfenced[bounds[1]][0] if bounds[1] < len(unfenced) else len(raw)
    child = len(HEADING.match(section[0][1].strip()).group(1)) + 1
    blocks: list[tuple[str, list[str], int]] = []
    for index, line in section[1:]:
        heading = HEADING.match(line.strip())
        if heading and len(heading.group(1)) == child:
            blocks.append((heading.group(2), [], index))
        elif blocks:
            blocks[-1][1].append(line)
    starts = [start for _, _, start in blocks] + [end]
    texts = ["\n".join(raw[start + 1:stop]) for start, stop in zip(starts, starts[1:])]
    kept = {}
    for number, (title, block, _) in enumerate(blocks, 1):
        scope, lines = split_scope(block)
        criteria, rest = split_criteria(lines)
        if criteria:
            kept[number] = (title, criteria, rest, scope)
    renumber = {old: new for new, old in enumerate(kept, 1)}
    parts = []
    for old, (title, criteria, lines, scope) in kept.items():
        depends = _split_depends(lines, old)
        if depends is not None and not set(depends) <= renumber.keys():
            depends = None
        parts.append(SplitPart(
            title=title,
            criteria=criteria,
            estimate=plan_estimate("\n".join(lines)),
            depends=None if depends is None else tuple(renumber[number] for number in depends),
            risk=split_risk(lines),
            scope=scope,
            design_refs=split_design_ref_field(lines),
            goal=split_goal(lines),
            touches=split_touches(lines),
            sections=slice_sections(texts[old - 1], SLICE_SECTIONS),
        ))
    return tuple(parts) if len(parts) >= 2 else ()


def split_scope(lines: list[str]) -> tuple[str, list[str]]:
    for start, label in enumerate(lines):
        match = _SPLIT_SCOPE.match(label.rstrip())
        if not match:
            continue
        scope = [match.group(1)] if match.group(1) else []
        end = start + 1
        while end < len(lines):
            line = lines[end]
            item = _SPLIT_ITEM.match(line)
            if HEADING.match(line) or _SPLIT_FIELD.match(line):
                break
            if item and not line[0].isspace() and _SPLIT_CRITERION.match(item.group(1)):
                break
            if scope and not scope[-1].strip() and not item and line.strip():
                break
            if scope or line.strip():
                scope.append(line)
            end += 1
        return _bounded_split_text(scope), lines[:start] + [""] + lines[end:]
    return "", lines


def split_criteria(lines: list[str]) -> tuple[tuple[str, ...], list[str]]:
    criteria: list[str] = []
    rest: list[str] = []
    open_item = blank = False
    indent = 0
    for line in lines:
        item = _SPLIT_ITEM.match(line)
        depth = len(line) - len(line.lstrip())
        nested = open_item and item and depth > indent
        if item and not nested and _SPLIT_CRITERION.match(item.group(1)):
            criteria.append(item.group(1))
            open_item, blank, indent = True, False, depth
            continue
        if not line.strip():
            blank = True
            rest.append(line)
            continue
        ends = (item and not nested) or HEADING.match(line.strip()) or _SPLIT_FIELD.match(line)
        if open_item and not ends and (not blank or line[:1].isspace()):
            criteria[-1] = f"{criteria[-1]} {line.strip()}"
        else:
            open_item = False
            if not depth:
                rest.append(line)
        blank = False
    return tuple(criteria), rest


def split_risk(lines: list[str]) -> str | None:
    for line in lines:
        match = _SPLIT_RISK.match(line.strip())
        if match:
            value = match.group(1).lower()
            return value if value in ("low", "high") else None
    return None


def split_goal(lines: list[str]) -> str | None:
    for line in lines:
        match = _SPLIT_GOAL.match(line.strip())
        if match and match.group(1):
            return match.group(1)
    return None


def split_touches(lines: list[str]) -> tuple[str, ...] | None:
    found = [line for line in lines if _SPLIT_TOUCHES.match(line.strip())]
    if not found:
        return None
    return tuple(sorted(parse_gate_lines("\n".join(found), "").touches))


def split_design_ref_field(lines: list[str]) -> tuple[str, ...] | None:
    found = False
    refs: list[str] = []
    for line in lines:
        match = _SPLIT_DESIGN_REF.match(line)
        if match is None:
            continue
        found = True
        value, inner, mark = match["value"], match["inner"], match["open"]
        if inner:
            value = value[: -len(inner)] if value.endswith(inner) else inner + value
        if mark and not (match["close"] or match["late"]) and value.endswith(mark):
            value = value[: -len(mark)]
        tokens = [token for raw in re.split(r"[\s,]+", value.strip()) if (token := raw.strip("`"))]
        if not tokens or (len(tokens) == 1 and tokens[0].lower() == "none"):
            continue
        refs.extend(tokens)
    if not found:
        return None
    return tuple(dict.fromkeys(refs))


def _is_approved_design_ref(ref: str) -> bool:
    if not ref or ref.lower() == "none":
        return False
    if _DESIGN_REF_URL.fullmatch(ref):
        return True
    return bool(_DESIGN_REF_PATH.fullmatch(ref)) and ".." not in ref.split("/")


def approved_design_refs(refs: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(ref for ref in refs if _is_approved_design_ref(ref)))


def unapproved_design_refs(part: SplitPart, parent: tuple[str, ...]) -> tuple[str, ...]:
    if not part.design_refs:
        return ()
    allowed = set(approved_design_refs(parent))
    return tuple(dict.fromkeys(ref for ref in part.design_refs if ref not in allowed))


def _split_depends(lines: list[str], number: int) -> tuple[int, ...] | None:
    for line in lines:
        match = _SPLIT_DEPENDS.search(line)
        if match is None:
            continue
        value = match.group(1)
        if value.lower() == "none":
            return ()
        if not _SPLIT_REFS.fullmatch(value):
            return None
        refs = tuple(sorted({int(ref) for ref in re.findall(r"\d+", value)}))
        return refs if all(0 < ref < number for ref in refs) else None
    return None


def split_marker(comment_id: str, part: int) -> str:
    return f"<!-- orch-split plan={comment_id} part={part} -->"


_SPLIT_MARKER = re.compile(r"<!-- orch-split plan=(\S+) part=\d+ -->")


def split_marker_plans(body: str | None) -> frozenset[str]:
    """The plan comment ids of the split markers on body's own lines."""
    return frozenset(
        match[1] for line in (body or "").splitlines() if (match := _SPLIT_MARKER.fullmatch(line.strip()))
    )


def split_link_marker(comment_id: str) -> str:
    return f"<!-- orch-split-link plan={comment_id} -->"


def split_issue(
    issue: str,
    plan_url: str,
    comment_id: str,
    number: int,
    part: SplitPart,
    risk: str,
    depends_on: tuple[int, ...],
    journeys: tuple[Journey, ...] = (),
    design_refs: tuple[str, ...] = (),
    *,
    goal: tuple[str, ...] = (),
    out_of_scope: tuple[str, ...] = (),
    touches: Collection[str] = (),
    sections: tuple[tuple[str, str], ...] = (),
    conflicts: tuple[str, ...] = (),
) -> tuple[str, str]:
    """The child issue's title and body; `journeys`, `design_refs` and the keyword arguments come from the parent."""
    from lib.feeder.template import BODY_LIMIT

    depends = ", ".join(f"#{ref}" for ref in depends_on) or "none"
    criteria = "".join(f"- {criterion}\n" for criterion in part.criteria)
    goal_text = "\n\n".join(_ungated((part.goal,) if part.goal else goal))
    goal_section = f"## Goal\n\n{goal_text}\n\n" if goal_text else ""
    promise = _parent_promise(issue, part, goal, sections, goal_text)
    scope = f"## Scope\n\n{_defuse_gate_lines(part.scope)}\n\n" if part.scope else ""
    excluded = "".join(f"- {item}\n" for item in _ungated(out_of_scope))
    excluded_section = f"## Out of scope\n\n{excluded}\n" if excluded else ""
    write_set = _split_write_set(part, touches)
    touches_line = f"Touches: {', '.join(write_set)}\n" if write_set else ""
    estimate = "" if part.estimate is None else f"Estimate: {part.estimate}\n\n"
    head = (
        f"Split from #{issue} (plan {plan_url}).\n\n"
        f"Risk: {risk}\nPlan first: no\nDepends on: {depends}\n"
        f"Conflicts with: {', '.join(conflicts) or 'none'}\n{touches_line}"
        f"{_split_features(part.criteria, journeys)}"
        f"{_split_design_refs(part, design_refs)}\n{goal_section}{promise}{scope}"
    )
    tail = (
        f"{excluded_section}"
        f"## Acceptance criteria\n\n{criteria}\n{estimate}{split_marker(comment_id, number)}"
    )
    worst = ", ".join(f"#{SPLIT_DEPENDS_WORST}" for _ in depends_on) or "none"
    room = BODY_LIMIT - len(head) - len(tail) - (len(worst) - len(depends))
    inherited = _inherited_sections(issue, part.sections, sections, room)
    body = head + inherited + tail
    return (part.title or f"Part {number} of #{issue}")[:256], body


def _parent_promise(
    issue: str, part: SplitPart, goal: tuple[str, ...], sections: tuple[tuple[str, str], ...], shown: str
) -> str:
    """The parent's promise, quoted with its source; a paragraph the body's own Goal already
    shows is left out, and the label says so, so a later child with another Goal restores it."""
    found = dict(sections)
    carried = _PARENT_GOAL.fullmatch(found.get("Parent goal", ""))
    if carried and len(_unquoted(carried["quote"], carried["source"])) <= PROMISE_LIMIT:
        source, label = carried["source"], carried["label"]
        paragraphs = _paragraphs("\n".join(line[2:] for line in carried["quote"].split("\n")))
        if label.endswith(_ALSO_GOAL):
            label, paragraphs = label.removesuffix(_ALSO_GOAL), paragraphs + list(goal)
    else:
        legacy = [heading for heading in PROMISE_SECTIONS if found.get(heading)]
        if not goal and legacy:
            label, text = ", ".join(legacy), "\n\n".join(found[heading] for heading in legacy)
        elif goal and part.goal:
            label, text = "Goal", "\n\n".join(goal)
        else:
            return ""
        if len(text) > PROMISE_LIMIT:
            text = f"{text[:PROMISE_LIMIT]}\n[cut at {PROMISE_LIMIT} of {len(text)} characters; read the rest in #{issue}]"
        source, paragraphs = issue, _paragraphs(text)
    own = _paragraphs(shown)
    kept = [left for paragraph in paragraphs if (left := _without(own, paragraph))]
    if kept != paragraphs:
        label += _ALSO_GOAL
    quote = _defuse_gate_lines("\n\n".join(kept)) or ">"
    return f"## Parent goal\n\nFrom #{source} ({label}):\n\n{quote}\n\n"


def _without(shown: list[str], paragraph: str) -> str:
    """`paragraph` less each of the `shown` paragraphs it holds as whole sentences."""
    left = paragraph
    for text in shown:
        words = r"\s+".join(map(re.escape, text.split()))
        end = r"(?=\s|\Z)" if re.search(r"[.!?;]\Z", text.strip()) else r"(?=[ \t]*\Z)"
        left = re.sub(rf"(?:\A|(?<=[.!?;]\s)|(?<=\n))[ \t]*{words}{end}[ \t]*", "", left)
    return paragraph if left == paragraph else re.sub(r"\n[ \t]*(?=\n)", "", left).strip()


def _paragraphs(text: str) -> list[str]:
    return [paragraph.strip("\n") for paragraph in re.split(r"\n[ \t]*\n", text) if paragraph.strip()]


def _unquoted(quote: str, source: str) -> str:
    text = "\n".join(line[2:] for line in quote.split("\n"))
    return re.sub(rf"\n\[cut at {PROMISE_LIMIT} of \d+ characters; read the rest in #{source}\]$", "", text)


def _inherited_sections(
    issue: str, own: tuple[tuple[str, str], ...], parent: tuple[tuple[str, str], ...], room: int
) -> str:
    mine, theirs = dict(own), dict(parent)
    blocks = {
        heading: f"## {heading}\n\n{_defuse_gate_lines(text)}\n\n"
        for heading in SLICE_SECTIONS
        if (text := mine.get(heading) or theirs.get(heading))
    }
    kept = [heading for heading in blocks if heading not in mine]
    while kept and (sum(len(blocks[h]) for h in kept) > INHERITED_LIMIT or len("".join(blocks.values())) >= room):
        heading = kept.pop()
        blocks[heading] = f"## {heading}\n\n({heading} is in the parent ticket #{issue})\n\n"
    return "".join(blocks.values())


def _ungated(paragraphs: Iterable[str]) -> tuple[str, ...]:
    """The inherited paragraphs that would not act as the child's own gate lines."""
    return tuple(text for text in paragraphs if not parse_gate_lines(text, ""))


def split_write_paths(part: SplitPart, *, include_goal: bool = False, as_globs: bool = False) -> tuple[str, ...]:
    """The paths the part writes: its `Touches:` field, else every path its prose names
    except the read-only ones (see `_read_only_words`). `as_globs` keeps the prose paths' outer wildcards."""
    if part.touches is not None:
        return part.touches
    fields = (
        (part.title, part.goal or "", part.scope, *part.criteria)
        if include_goal
        else (part.title, part.scope, *part.criteria)
    )
    text = "\n".join(fields)
    if as_globs:
        text = unbolded(text)
    read_paths = path_globs if as_globs else path_tokens
    named: list[str] = []
    for sentence in _SENTENCE_END.split(text):
        words = sentence.split()
        read_only = _read_only_words(words)
        named += [path for i, word in enumerate(words) if i not in read_only for path in read_paths(word)]
    return tuple(dict.fromkeys(named))


def _bare(word: str) -> str:
    return word.strip("`'\"()[]<>*_").rstrip(",:!?").lower()


def _marker_end(words: list[str], i: int) -> int | None:
    """The index after the read-only marker at word `i`, or None. The markers are `read-only`,
    `read only`, `read from`, `anchor` and `for`/`as`/`a reference`; a path is never a marker."""
    if path_tokens(words[i]):
        return None
    word = _bare(words[i])
    if re.fullmatch(r"read-?only|anchors?", word):
        return i + 1
    if word == "reference" and i and _bare(words[i - 1]) in ("for", "as", "a"):
        return i + 1
    if re.fullmatch(r"read(?:s|ing)?", word) and i + 1 < len(words) and _bare(words[i + 1]) in ("only", "from"):
        return i + 2
    return None


def _reachable(words: list[str], first: int, last: int) -> bool:
    """Whether at most `_ANCHOR_REACH` words and no comma lie between words `first` and `last`."""
    return last - first - 1 <= _ANCHOR_REACH and not any(word.endswith(",") for word in words[first:last])


def _modifies_other_noun(words: list[str], end: int) -> bool:
    """Whether the marker ending before word `end` describes the plain word after it, as in `read-only queries`."""
    if end >= len(words) or words[end - 1][-1] in ",:)" or path_tokens(words[end]):
        return False
    word = _bare(words[end])
    return word.isalpha() and word not in _MARKER_LINKS


def _read_only_words(words: list[str]) -> set[int]:
    """The indexes of the path words a read-only marker covers. A marker that describes another
    word (`read-only queries`) covers none. A marker ending in `:`, or `read from`, covers the
    list of paths after it, and one whose phrase ends `is <path>` covers that path. Any other
    covers the nearer of the path before it and the list after it, within `_ANCHOR_REACH`
    words and not across a comma."""
    paths = [i for i, word in enumerate(words) if path_tokens(word)]
    covered: set[int] = set()
    i = 0
    while i < len(words):
        end = _marker_end(words, i)
        if end is None:
            i += 1
            continue
        while end < len(words) and (later := _marker_end(words, end)) is not None:
            end = later
        if _modifies_other_noun(words, end):
            i = end
            continue
        after = next((j for j in paths if j >= end), None)
        named = (
            after is not None
            and _bare(words[after - 1]) in ("is", "are")
            and not any(word.endswith(",") for word in words[end - 1 : after])
        )
        if after is not None and not (named or _reachable(words, end - 1, after)):
            after = None
        before = next((j for j in reversed(paths) if j < i and _reachable(words, j, i)), None)
        lists = named or words[end - 1].endswith(":") or _bare(words[end - 1]) == "from"
        if after is not None and (lists or before is None or after - end < i - before - 1):
            covered |= _path_list(words, after, paths)
        elif before is not None and not lists:
            covered.add(before)
        i = end
    return covered


def _path_list(words: list[str], start: int, paths: list[int]) -> set[int]:
    """The path at `start` and the paths listed after it with commas, `and` or `or`."""
    listed = {start}
    j = start
    while True:
        k = j + 1 + (j + 1 < len(words) and _bare(words[j + 1]) in _LIST_JOINERS)
        if k not in paths or words[j].rstrip(",").endswith(")") or not (words[j].endswith(",") or k == j + 2):
            return listed
        listed.add(k)
        j = k


def _split_write_set(
    part: SplitPart,
    parent: Collection[str],
    *,
    include_goal: bool = False,
) -> tuple[str, ...]:
    return tuple(path for path in split_write_paths(part, include_goal=include_goal) if path_matches(parent, path))


def missing_qa_parts(
    parts: Sequence[SplitPart],
    qa_paths: Collection[str],
    parent_touches: Collection[str] = (),
) -> tuple[int, ...]:
    if not qa_paths:
        return ()
    missing: list[int] = []
    for number, part in enumerate(parts, 1):
        write_paths = (
            _split_write_set(part, parent_touches, include_goal=True)
            if parent_touches
            else split_write_paths(part, include_goal=True)
        )
        if any(matches_at_or_under(qa_paths, path) for path in write_paths) and not any(
            qa_tag(criterion) is not None for criterion in part.criteria
        ):
            missing.append(number)
    return tuple(missing)


def _split_design_refs(part: SplitPart, parent: tuple[str, ...]) -> str:
    approved = approved_design_refs(parent)
    if part.design_refs is None:
        selected = approved
    else:
        allowed = set(approved)
        selected = tuple(dict.fromkeys(ref for ref in part.design_refs if ref in allowed))
    return f"Design ref: {', '.join(selected)}\n" if selected else ""


def _split_named(criteria: tuple[str, ...], parent: tuple[Journey, ...]) -> tuple[str, ...]:
    """The journey ids the part's qa criteria drive, in order."""
    tags = [tag for criterion in criteria if (tag := qa_tag(criterion)) is not None]
    named = dict.fromkeys(i for tag in tags for i in tag.journeys)
    if any(not tag.journeys for tag in tags):
        named.update(dict.fromkeys(journey.id for journey in parent))
    return tuple(named)


def _split_features(criteria: tuple[str, ...], parent: tuple[Journey, ...]) -> str:
    """The `Features:` line naming the journeys the part's qa criteria drive, or nothing."""
    new = {journey.id for journey in parent if journey.new}
    ids = [f"new:{i}" if i in new else i for i in _split_named(criteria, parent)]
    return f"Features: {', '.join(ids)}\n" if ids else ""


def split_journeys(
    parts: tuple[SplitPart, ...], parent: tuple[Journey, ...]
) -> tuple[tuple[Journey, ...], ...]:
    """The parent's journeys as each part sees them: one a dependency ancestor names has landed, so is not new."""
    landed: list[frozenset[str]] = []
    for depends in split_dependencies(parts):
        landed.append(frozenset().union(
            *(landed[ref - 1] | set(_split_named(parts[ref - 1].criteria, parent)) for ref in depends)
        ))
    return tuple(
        tuple(replace(journey, new=journey.new and journey.id not in ids) for journey in parent)
        for ids in landed
    )


def _first_parent(pattern: re.Pattern[str], body: str) -> int | None:
    for line in non_fenced_lines(body):
        match = pattern.match(line)
        if match:
            return int(match.group(1))
    return None


def split_parent(body: str) -> int | None:
    return _first_parent(_SPLIT_FROM, body)


def followup_parent(body: str) -> int | None:
    return _first_parent(_FOLLOWUP_OF, body)


def parked_on_issues(body: str) -> tuple[int, ...]:
    """The issues a body says its work was parked on: how promotions named them before `Follow-up of`."""
    found = (int(number) for line in non_fenced_lines(body) for number in _PARKED_ON.findall(line))
    return tuple(dict.fromkeys(found))


def parked_followup_pr(title: str, body: str) -> int | None:
    """The PR a parked follow-up issue came from, by the title and marker Factory files it with."""
    match = FOLLOWUP_TITLE_PATTERN.match(title)
    if match is None or not any(_FOLLOWUP_MARKER.fullmatch(line.strip()) for line in body.splitlines()):
        return None
    return int(match.group(1))


def split_record(text: str) -> str | None:
    for line in unfenced_lines(text):
        line = line.strip()
        if _SPLIT_LINK.fullmatch(line) or _SPLIT_INTO.match(line):
            return line
    return None


def split_dependencies(parts: tuple[SplitPart, ...]) -> tuple[tuple[int, ...], ...]:
    return tuple(
        (number - 1,) if part.depends is None and number > 1 else part.depends or ()
        for number, part in enumerate(parts, 1)
    )


def split_comment(comment_id: str, issues: tuple[int, ...]) -> str:
    filed = ", ".join(f"#{issue}" for issue in issues)
    return f"The plan's proposed split is filed as {filed}.\n\n{split_link_marker(comment_id)}"


def split_limit_marker(comment_id: str) -> str:
    return f"<!-- orch-split-depth plan={comment_id} -->"


def split_limit_comment(comment_id: str, reason: str, filed: tuple[int, ...] = ()) -> str:
    already = (
        f" Parts already filed: {', '.join(f'#{number}' for number in filed)}. "
        "Account for them in the decision so their work is not done twice."
        if filed
        else ""
    )
    return (
        f"This plan is over the size line, and Factory will not file its proposed split: {reason}. "
        "The ticket stays open and waits for a decision: build it as planned, narrow its scope, "
        f"or file the parts by hand and close this PR.{already}\n\n{split_limit_marker(comment_id)}"
    )


@dataclass(frozen=True)
class FollowupFilingGroup:
    repo: str
    issue_number: int
    ticket_ids: tuple[str, ...]
    comment_ids: tuple[str, ...]
    titles: tuple[str, ...]
    additions: tuple[tuple[str, str | None], ...] = ()
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class FollowupIssueSnapshot:
    repo: str
    number: int
    state: str
    is_pull_request: bool
    title: str
    body: str
    labels: tuple[str, ...]
    created_at: float
    author: str | None = None
    author_type: str | None = None
    comment_count: int | None = None
    closed_by: str | None = None
    closed_by_type: str | None = None
    assignees: tuple[str, ...] = ()


@dataclass(frozen=True)
class FollowupIssueComment:
    id: str
    author: str | None
    author_type: str | None
    body: str
    created_at: float


@dataclass(frozen=True)
class OpenTicketRef:
    ref: Ref
    body: str


@dataclass(frozen=True)
class LinearOpenInventoryState:
    project_ids: tuple[str, ...]
    phase: Literal["scan", "delta"]
    started_at: float
    updated_at: float
    after_cursor: str | None = None
    pages: int = 0
    empty_pages: int = 0
    delta_since: float | None = None
    delta_started_at: float | None = None
    delta_after: str | None = None
    delta_resumed: bool = False
    delta_rounds: int = 0
    delta_pages: int = 0


class LinearOpenInventoryConflict(ValueError):
    """Raised when a paginated Linear open-ticket inventory repeats a ticket or cursor."""


class LinearOpenInventoryStore(Protocol):
    def load(self) -> LinearOpenInventoryState | None: ...

    def clear(self) -> None: ...

    def has_cursor(self, phase: Literal["scan", "delta"], cursor: str) -> bool: ...

    def save_state(self, state: LinearOpenInventoryState) -> None: ...

    def save_scan_page(
        self,
        state: LinearOpenInventoryState,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        cursor: str | None = None,
    ) -> None: ...

    def save_delta_page(
        self,
        state: LinearOpenInventoryState,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        round_number: int,
        cursor: str | None = None,
        reset_cursors: bool = False,
    ) -> None: ...

    def finish_scan(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
    ) -> tuple[OpenTicketRef, ...]: ...

    def finish_delta(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        round_number: int,
    ) -> tuple[OpenTicketRef, ...]: ...


@dataclass(frozen=True)
class FollowupCandidateDecision:
    group: FollowupFilingGroup
    eligible: bool
    reason: str
    issue: FollowupIssueSnapshot | None = None


@dataclass(frozen=True)
class FollowupDeferred:
    repo: str
    issue_number: int | None
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class FollowupSelection:
    eligible: tuple[FollowupCandidateDecision, ...]
    preserved: tuple[FollowupCandidateDecision, ...]
    deferred: tuple[FollowupDeferred, ...]
    referenced_by_open: frozenset[Ref]
    dependency_error: str | None = None

    @property
    def complete(self) -> bool:
        return self.dependency_error is None and not self.deferred


@dataclass(frozen=True)
class FollowupSweepSchedule:
    last_completed_at: float | None = None
    retry_at: float | None = None
    failures: int = 0

    def is_due(self, now: float) -> bool:
        if self.retry_at is not None:
            return now >= self.retry_at
        if self.last_completed_at is None:
            return True
        return now >= self.last_completed_at + FOLLOWUP_SWEEP_SECONDS

    def on_complete(self, now: float) -> FollowupSweepSchedule:
        return FollowupSweepSchedule(last_completed_at=now, retry_at=None, failures=0)

    def on_incomplete(self, now: float) -> FollowupSweepSchedule:
        failures = self.failures + 1
        return FollowupSweepSchedule(
            last_completed_at=self.last_completed_at,
            retry_at=now + sweep_retry_backoff_seconds(failures),
            failures=failures,
        )


@dataclass(frozen=True)
class FollowupCloseOutcome:
    repo: str
    issue_number: int
    action: Literal["closed", "reconciled"]
    rows_updated: int


@dataclass(frozen=True)
class FollowupSweepResult:
    ran: bool
    closed: tuple[FollowupCloseOutcome, ...] = ()
    reconciled: tuple[FollowupCloseOutcome, ...] = ()
    preserved: tuple[FollowupCandidateDecision, ...] = ()
    deferred: tuple[FollowupDeferred, ...] = ()
    dependency_error: str | None = None
    complete: bool = True


def incoming_dependency_refs(open_tickets: Iterable[OpenTicketRef]) -> frozenset[Ref]:
    refs: set[Ref] = set()
    for ticket in open_tickets:
        if (
            not isinstance(ticket, OpenTicketRef)
            or not isinstance(ticket.ref, Ref)
            or not isinstance(ticket.body, str)
        ):
            raise TypeError("open_tickets entries must be OpenTicketRef with Ref and str body")
        own = Ref(ticket.ref.tracker, ticket.ref.repo.lower(), ticket.ref.key)
        for target in parse_gate_lines(ticket.body, own.repo).blocked_by:
            if target.tracker == "github" and target != own:
                refs.add(target)
    return frozenset(refs)


def is_followup_title(title: str) -> bool:
    return FOLLOWUP_TITLE_PATTERN.fullmatch(title) is not None


def _normalize_text(text: str) -> str:
    return re.sub(r"\r\n?", "\n", text).strip()


def _is_github_bot(author: str, author_type: str | None) -> bool:
    return author_type == "Bot" or (author_type is None and author.lower().endswith("[bot]"))


def _attributable_logins(
    issue: FollowupIssueSnapshot, factory_logins: Collection[str]
) -> set[str]:
    attributable = {login.casefold() for login in factory_logins if login and login.strip()}
    if issue.author and issue.author.strip():
        attributable.add(issue.author.casefold())
    return attributable


def has_followup_provenance(
    group: FollowupFilingGroup, issue: FollowupIssueSnapshot
) -> bool:
    return (
        issue.repo.lower() == group.repo.lower()
        and issue.number == group.issue_number
        and not issue.is_pull_request
        and is_followup_title(issue.title)
        and issue.title in group.titles
        and any(has_marker(issue.body, followup_marker(cid)) for cid in group.comment_ids)
    )


def _is_exact_auto_close_body(body: str, group: FollowupFilingGroup) -> bool:
    marker = auto_close_marker(group.repo, group.issue_number)
    if not has_marker(body, marker):
        return False
    return _normalize_text(body) == _normalize_text(
        auto_close_comment(group.repo, group.issue_number)
    )


def is_auto_close_comment(
    comment: FollowupIssueComment,
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
    *,
    factory_logins: Collection[str] = (),
) -> bool:
    if not comment.author or not comment.author.strip():
        return False
    if not _is_exact_auto_close_body(comment.body, group):
        return False
    if _is_github_bot(comment.author, comment.author_type):
        return True
    return comment.author.casefold() in _attributable_logins(issue, factory_logins)


def find_auto_close_comment(
    comments: Sequence[FollowupIssueComment],
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
    *,
    factory_logins: Collection[str] = (),
) -> FollowupIssueComment | None:
    return next(
        (
            comment
            for comment in comments
            if is_auto_close_comment(
                comment,
                group,
                issue,
                factory_logins=factory_logins,
            )
        ),
        None,
    )


def could_be_auto_closed_by_factory(
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
) -> bool:
    return (
        has_followup_provenance(group, issue)
        and has_auto_close_body_marker(issue.body, group.repo, group.issue_number)
        and issue.comment_count != 0
    )


def can_reconcile_auto_close(
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
    comments: Sequence[FollowupIssueComment],
    *,
    factory_logins: Collection[str] = (),
) -> bool:
    if not could_be_auto_closed_by_factory(group, issue):
        return False
    if comment_history_mismatch(issue, comments) is not None:
        return False
    notice_ids = set(
        auto_close_body_notice_ids(issue.body, group.repo, group.issue_number)
    )
    if not notice_ids:
        return False
    return any(
        comment.id in notice_ids
        and is_auto_close_comment(comment, group, issue, factory_logins=factory_logins)
        for comment in comments
    )


def is_machine_followup_comment(
    comment: FollowupIssueComment,
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
    *,
    factory_logins: Collection[str] = (),
    own_notice_comment_id: str | None = None,
) -> bool:
    if (
        own_notice_comment_id is not None
        and comment.id == own_notice_comment_id
        and _is_exact_auto_close_body(comment.body, group)
    ):
        return True
    if not comment.author or not comment.author.strip():
        return False
    if _is_github_bot(comment.author, comment.author_type):
        return True
    if is_auto_close_comment(comment, group, issue, factory_logins=factory_logins):
        return True
    if comment.author.casefold() not in _attributable_logins(issue, factory_logins):
        return False
    normalized = _normalize_text(comment.body)
    for comment_id, addition_text in group.additions:
        if addition_text is not None:
            if normalized == _normalize_text(addition_text):
                return True
        else:
            marker = followup_marker(comment_id)
            if (
                not has_marker(issue.body, marker)
                and has_marker(comment.body, marker)
                and normalized.startswith("Follow-up findings from the round ")
                and normalized.endswith(marker)
            ):
                return True
    return False


def _promotion_labels(
    intake_label: str | None = None,
    intake_labels: Collection[str] = (),
) -> set[str]:
    labels = {DEFAULT_FOLLOWUP_INTAKE_LABEL.casefold()}
    if intake_label and intake_label.strip():
        labels.add(intake_label.strip().casefold())
    for label in intake_labels:
        if label and label.strip():
            labels.add(label.strip().casefold())
    return labels


def evaluate_followup_issue_guards(
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
    *,
    referenced_by_open: Collection[Ref],
    now: float,
    intake_label: str | None = None,
    intake_labels: Collection[str] = (),
    takers: Collection[str] | None = None,
) -> FollowupCandidateDecision | None:
    """takers: on a shared repo, the lowercased logins whose issues this Factory takes."""
    if issue.repo.lower() != group.repo.lower() or issue.number != group.issue_number:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="provenance-mismatch", issue=issue
        )
    if issue.is_pull_request:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="pull-request", issue=issue
        )
    if issue.state.lower() != "open":
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="closed", issue=issue
        )
    if not is_followup_title(issue.title) or issue.title not in group.titles:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="title-mismatch", issue=issue
        )
    if not any(has_marker(issue.body, followup_marker(cid)) for cid in group.comment_ids):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="provenance-mismatch", issue=issue
        )
    if now - issue.created_at < FOLLOWUP_STALE_SECONDS:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="too-young", issue=issue
        )
    if takers is not None and issue.assignees and not all(name.lower() in takers for name in issue.assignees):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="assigned-elsewhere", issue=issue
        )
    promotion_labels = _promotion_labels(intake_label, intake_labels)
    current_labels = {label.casefold() for label in issue.labels}
    if any(label.casefold() in current_labels for label in group.labels):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="backlog-parked", issue=issue
        )
    if current_labels & promotion_labels:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="promotion-label", issue=issue
        )
    if current_labels & FOLLOWUP_URGENT_LABELS:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="urgent-label", issue=issue
        )
    if github_ref(group.repo, group.issue_number) in referenced_by_open:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="incoming-dependency", issue=issue
        )
    if has_auto_close_body_marker(issue.body, group.repo, group.issue_number):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="already-auto-closed", issue=issue
        )
    return None


def comment_history_mismatch(
    issue: FollowupIssueSnapshot, comments: Sequence[FollowupIssueComment]
) -> str | None:
    if len({comment.id for comment in comments}) != len(comments):
        return "comment history contained duplicate comment ids"
    if issue.comment_count is None:
        return None
    if (
        isinstance(issue.comment_count, bool)
        or not isinstance(issue.comment_count, int)
        or issue.comment_count < 0
        or len(comments) != issue.comment_count
    ):
        return (
            f"comment count mismatch: expected {issue.comment_count}, "
            f"fetched {len(comments)}"
        )
    return None


def evaluate_followup_eligibility(
    group: FollowupFilingGroup,
    issue: FollowupIssueSnapshot,
    comments: Sequence[FollowupIssueComment],
    *,
    referenced_by_open: Collection[Ref],
    now: float,
    intake_label: str | None = None,
    intake_labels: Collection[str] = (),
    factory_logins: Collection[str] = (),
    own_notice_comment_id: str | None = None,
) -> FollowupCandidateDecision:
    blocked = evaluate_followup_issue_guards(
        group,
        issue,
        referenced_by_open=referenced_by_open,
        now=now,
        intake_label=intake_label,
        intake_labels=intake_labels,
    )
    if blocked is not None:
        return blocked
    if comment_history_mismatch(issue, comments) is not None:
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="comment-count-mismatch", issue=issue
        )
    if any(
        not is_machine_followup_comment(
            comment,
            group,
            issue,
            factory_logins=factory_logins,
            own_notice_comment_id=own_notice_comment_id,
        )
        for comment in comments
    ):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="human-comment", issue=issue
        )
    if own_notice_comment_id is not None and not any(
        comment.id == own_notice_comment_id
        and _is_exact_auto_close_body(comment.body, group)
        for comment in comments
    ):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="notice-missing", issue=issue
        )
    if own_notice_comment_id is not None:
        notice_id_for_fit: str | None = own_notice_comment_id
    else:
        existing_notice = find_auto_close_comment(
            comments, group, issue, factory_logins=factory_logins
        )
        notice_id_for_fit = None if existing_notice is None else existing_notice.id
    if (
        notice_id_for_fit is None
        or _AUTO_CLOSE_NOTICE_ID.fullmatch(notice_id_for_fit) is not None
    ) and not can_fit_auto_close_body_marker(
        issue.body, group.repo, group.issue_number, notice_id_for_fit
    ):
        return FollowupCandidateDecision(
            group=group, eligible=False, reason="body-too-large", issue=issue
        )
    return FollowupCandidateDecision(
        group=group, eligible=True, reason="eligible", issue=issue
    )
