"""The intake template: parsing a ticket body, the issue records, and the PR body, brief and go texts."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock, html_block
from markdown_it.token import Token

from lib.brief_comment import FACTORY_MD_HEADING
from lib.dispatch.types import StackParent
from lib.dispatcher import Comment
from lib.factory_md import FactoryConfig, FactoryContext
from lib.feeder.gates import PlanMode, plan_scope
from lib.feeder_gates import (
    BLOCK_MARKDOWN,
    _strip_raw_html_comments,
    is_main_fix,
    limit_references,
    path_matches,
    unfenced_lines,
)
from lib.github_actions import CI_SKIP_DIRECTIVE
from lib.handoff import Handoff, HandoffError, format_comment, parse_comment
from lib.journeys import Journey, JourneyCode, QaCriterion, QaPlan, parse_features, problems, qa_tag
from lib.pr_title import initial_pr_title
from lib.ticket_type import TICKET_TYPES

ORCHESTRATOR = "grok-bot"

URGENT_LABELS = frozenset({"urgent", "priority:urgent"})
BUG_LABELS = frozenset({"bug"})
RISK_HIGH_LABEL = "risk:high"

LINEAR_URGENT_PRIORITY = 1

BODY_LIMIT = 20_000

# -- intake template (#204) ----------------------------------------------------

_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_SECTION_HEADING = r"^(?:\*\*|__)?{name}(?:\*\*|__)?:?$"
_DESIGN_HEADING = re.compile(
    r"^design(?:\s*&\s*ux)?(?:\s+spec(?:ification)?)?(?:\s*:)?$",
    re.IGNORECASE,
)
_SECTIONS = {
    key: (re.compile(_SECTION_HEADING.format(name=name), re.IGNORECASE), paragraphs)
    for key, name, paragraphs in (
        ("criteria", r"acceptance\s+criteria", False),
        ("goal", r"goal", True),
        ("assumed_environment", r"assumed\s+environment", True),
        ("out_of_scope", r"out\s+of\s+scope", True),
    )
}
_UNBOUNDED = re.compile(
    r"\b(?:every|everything|everywhere|all|any|anything|each|always|never|whatever|whenever)\b",
    re.IGNORECASE,
)
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?(.*)$")
_FIELD = r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?\s*{name}\s*(?:\*\*|__)?\s*:\s*(?:\*\*|__)?\s*(?P<value>.*?)\s*$"
_RISK_LINE = re.compile(_FIELD.format(name=r"risk"), re.IGNORECASE)
_GROUP_LINE = re.compile(_FIELD.format(name=r"review\s+group"), re.IGNORECASE)
_TARGET_LINE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?P<open>\*\*|__)?\s*target\s+branch\s*(?P<close>\*\*|__)?\s*:\s*(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
_TARGET_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,199}")
_TARGET_REFUSED = re.compile(r"\.\.|//|/\.|\.lock(?:/|$)|[./]$")
_EMPHASIZED = re.compile(r"^(\*\*|__|\*|_)(?P<inner>.+)\1$")
_CODE_SPAN = re.compile(r"^(?P<ticks>`{1,2}) ?(?P<inner>[^` ]+) ?(?P=ticks)$")
_LINEAR_MENTION = re.compile(
    r"\[(?P<link>[A-Z][A-Z0-9]*-\d+)\]\(https://linear\.app/[^/\s()]+/issue/(?P=link)(?:/[^\s()]*)?\)"
    r"|<issue\b[^>]*?\blabel=\"(?P<tag>[A-Z][A-Z0-9]*-\d+)\"[^>]*/>",
    re.IGNORECASE,
)
_PLAN_LINE = re.compile(_FIELD.format(name=r"plan\s+first(?:\s*\(yes\s*/\s*no\))?"), re.IGNORECASE)
_DEPENDS_LINE = re.compile(_FIELD.format(name=r"depends\s+on"), re.IGNORECASE)
_TYPE_LINE = re.compile(_FIELD.format(name=r"type"), re.IGNORECASE)
_FEATURES_LINE = re.compile(_FIELD.format(name=r"features"), re.IGNORECASE)
_DESIGN_REF_LINE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?P<open>\*\*|__)?\s*design\s+ref\s*(?P<close>\*\*|__)?\s*:"
    r"(?(open)(?(close)|(?P<late>(?P=open))?))\s*(?P<inner>\*\*|__)?(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
_HTTPS_REF = re.compile(r"https://[^\s<>`]+")
_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_OTHER_PRS = (
    re.compile(
        r"\b(?:other|every|all|any)\s+(?:other\s+)?(?:open\s+)?(?:PRs?|pull\s+requests?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bmerges?\s+(?:cleanly|without\s+(?:a\s+)?conflicts?)\s+(?:against|with)\b", re.IGNORECASE),
    re.compile(r"\b(?:PRs?|pull\s+requests?)\s*(?:#|number\s+|no\.\s*)?\d+\b", re.IGNORECASE),
    re.compile(r"/pull/\d+\b"),
)
_COMMENT_PERMALINK = re.compile(r"https?://[^\s\"'<>()]+?#issuecomment-\d+", re.IGNORECASE)
_MARKDOWN = MarkdownIt("commonmark").enable("strikethrough")
_LONG_RUN = re.compile(r"[^\S\r\n]{41,}|#{41,}")
CRITERION_LINT_LIMIT = 4_000
_OPS_TAG = re.compile(r"^(?:ops\s*:|\(ops\)|\[ops\])\s*", re.IGNORECASE)
_OPS_ACTION = re.compile(
    r"^(?:manually|by\s+hand)\b|^(?:restart|install|reboot|rotate)\s+the\b|\bon\s+the\s+box\b|"
    r"\b(?:Max|the\s+operator|an\s+operator)\s+(?:runs|installs|restarts|sets|rotates|deploys)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Defect:
    code: (
        Literal["no-criteria", "other-prs-criterion", "no-risk", "no-plan-first", "no-depends-on", "bad-type",
                "bad-target-branch", "stack-without-depends", "bad-design-ref"]
        | JourneyCode
    )
    reason: str


@dataclass(frozen=True)
class IntakeTemplate:
    """What a ticket body says in the intake template's fields."""

    criteria: tuple[str, ...] = ()
    ops_criteria: tuple[str, ...] = ()
    risk: str | None = None  # "low" or "high"; None when the template does not say
    risk_source: str | None = None  # "Risk line" or "risk:high label"
    plan_first: bool | None = None
    depends_on: str | None = None
    ticket_type: str | None = None
    journeys: tuple[Journey, ...] = ()
    qa_criteria: tuple[QaCriterion, ...] = ()
    defects: tuple[Defect, ...] = ()
    assumed_environment: tuple[str, ...] = ()
    out_of_scope: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    target_branch: str | None = None
    design_refs: tuple[str, ...] = ()
    goal: tuple[str, ...] = ()
    review_group: str | None = None


def _unfenced(body: str) -> list[str]:
    return list(unfenced_lines(body))


def _heading_text(inline: Token) -> str:
    parts: list[str] = []
    for child in inline.children or ():
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts).strip()


def _html_block_with_comments(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    if not html_block(state, start_line, end_line, silent):
        return False
    if silent:
        return True
    token = state.tokens[-1]
    _, in_comment = _strip_raw_html_comments(token.content, in_comment=False)
    next_line = state.line
    while in_comment and next_line < end_line:
        if not state.isEmpty(next_line) and state.sCount[next_line] < state.blkIndent:
            break
        line_text = state.getLines(next_line, next_line + 1, state.blkIndent, True)
        _, in_comment = _strip_raw_html_comments(line_text, in_comment=True)
        next_line += 1
    if next_line != state.line:
        state.line = next_line
        token.map = [start_line, next_line]
        token.content = state.getLines(start_line, next_line, state.blkIndent, True)
    return True


_HEADING_MARKDOWN = limit_references(MarkdownIt("commonmark").enable("strikethrough"))
_HEADING_MARKDOWN.block.ruler.at(
    "html_block",
    _html_block_with_comments,
    {"alt": ["paragraph", "reference", "blockquote"]},
)


def _has_design_heading(body: str) -> bool:
    tokens = _HEADING_MARKDOWN.parse(re.sub(r"\r\n?", "\n", body or ""))
    in_comment = False
    check_heading = False
    for token in tokens:
        if token.type == "html_block":
            _, in_comment = _strip_raw_html_comments(token.content, in_comment=in_comment)
            check_heading = False
        elif token.type == "heading_open":
            check_heading = not in_comment and token.level == 0 and token.tag in ("h2", "h3", "h4")
        elif token.type == "inline":
            if check_heading and _DESIGN_HEADING.match(_heading_text(token)):
                return True
            check_heading = False
            if in_comment:
                _, in_comment = _strip_raw_html_comments(token.content, in_comment=True)
        elif in_comment and token.type in ("fence", "code_block"):
            _, in_comment = _strip_raw_html_comments(token.content, in_comment=True)
            check_heading = False
        else:
            check_heading = False
    return False


def ui_surface_warnings(
    body: str,
    touches: Collection[str],
    qa_paths: Sequence[str],
    qa_criteria: Sequence[QaCriterion],
) -> tuple[str, ...]:
    if not qa_paths or qa_criteria:
        return ()
    matched = sorted({path for path in touches if path_matches(qa_paths, path)})
    if not matched or _has_design_heading(body):
        return ()
    paths = ", ".join(f"`{path}`" for path in matched)
    return (
        f"ticket touches UI paths under `qa.paths` ({paths}) but has no `## Design` section "
        "and no `qa:` criteria: add a design spec or a `qa:` criterion so the UI has a target",
    )


def _field(lines: Sequence[str], pattern: re.Pattern[str]) -> str | None:
    for line in lines:
        match = pattern.match(line)
        if match:
            return match.group("value").strip("*_ ").strip()
    return None


def _design_ref_value(lines: Sequence[str]) -> str | None:
    match = next(filter(None, map(_DESIGN_REF_LINE.match, lines)), None)
    if match is None:
        return None
    value, inner, mark = match["value"], match["inner"], match["open"]
    if inner:
        value = value[: -len(inner)] if value.endswith(inner) else inner + value
    if mark and not (match["close"] or match["late"]) and value.endswith(mark):
        value = value[: -len(mark)]
    return value.strip()


def _design_refs(value: str | None) -> tuple[tuple[str, ...], tuple[Defect, ...]]:
    if not value or value.lower() == "none":
        return (), ()
    refs: list[str] = []
    defects: list[Defect] = []
    for token in filter(None, (raw.strip("`") for raw in re.split(r"[\s,]+", value))):
        unsafe = (
            not _HTTPS_REF.fullmatch(token)
            and (_URI_SCHEME.match(token) or token[0] in "/\\" or ".." in re.split(r"[/\\]", token))
        )
        if unsafe:
            defects.append(Defect(
                "bad-design-ref",
                f"`Design ref:` entry `{token}` is not an https:// URL or a safe repo-relative path",
            ))
        else:
            refs.append(token)
    return tuple(dict.fromkeys(refs)), tuple(defects)


def parse_brief_design_refs(body: str) -> tuple[str, ...]:
    refs: list[str] = []
    inside = False
    for line in _unfenced(body):
        if line.strip() == "### Ticket":
            break
        if line.startswith("#"):
            inside = line.strip() == "### Design reference"
        elif inside and line.startswith("- "):
            refs.append(line[2:].strip())
    return tuple(refs)


def _is_target_branch(value: str) -> bool:
    return _TARGET_BRANCH.fullmatch(value) is not None and not _TARGET_REFUSED.search(value)


def _target_value(match: re.Match[str]) -> str:
    value, mark = match["value"], match["open"]
    if mark and not match["close"]:
        if value.startswith(mark):
            value = value[len(mark):].strip()
        elif value.endswith(mark):
            value = value[: -len(mark)].strip()
    if len(value) > 1_000:
        return value
    restored = _LINEAR_MENTION.sub(lambda m: (m["link"] or m["tag"]).lower(), value)
    for candidate in (value, restored):
        if _is_target_branch(candidate):
            return candidate
        wrapped = _EMPHASIZED.match(candidate) or _CODE_SPAN.match(candidate)
        if wrapped and _is_target_branch(wrapped["inner"]):
            return wrapped["inner"]
    return value


def _target_branch(lines: Sequence[str], head: str | None) -> tuple[str | None, Defect | None]:
    values = [_target_value(match) for match in map(_TARGET_LINE.match, lines) if match]
    if not values:
        return None, None
    if len(values) > 1:
        return None, Defect("bad-target-branch", f"{len(values)} `Target branch:` lines: keep one")
    (value,) = values
    if value.lower() == "default":
        return None, None
    if not _is_target_branch(value):
        return None, Defect("bad-target-branch", f"`Target branch: {value}` is not a plain branch name")
    if value == head:
        return None, Defect("bad-target-branch", f"`Target branch: {value}` is the ticket's own head branch")
    return value, None


def is_group_branch(group: str, target: str | None) -> bool:
    return bool(
        re.fullmatch(r"[A-Z][A-Z0-9]*-\d+", group) and target and _is_target_branch(target)
        and re.search(rf"(?i)(?:^|/){re.escape(group)}(?:-|$)", target)
    )


def _review_group(
    lines: Sequence[str], target: str | None, issue: IntakeIssue | None,
) -> tuple[str | None, Defect | None]:
    """A review group opts into stricter routing. Draft lint has no live Linear parent."""
    values = [m["value"].strip("*_ ") for m in map(_GROUP_LINE.match, lines) if m]
    if not values:
        return None, None
    group = _LINEAR_MENTION.sub(lambda m: m["link"] or m["tag"], values[0]).upper()
    if len(values) != 1 or not re.fullmatch(r"[A-Z][A-Z0-9]*-\d+", group):
        return None, Defect("bad-target-branch", "keep one `Review group:` line with the Linear parent identifier")
    if not is_group_branch(group, target):
        return None, Defect("bad-target-branch", f"set `Target branch:` to the Linear branch for {group}")
    if issue is not None and (
        issue.tracker != "linear" or group == issue.key or group != issue.parent_identifier
        or target != issue.parent_branch
    ):
        return None, Defect("bad-target-branch", f"verify the direct Linear parent is {group} and its branch is {target}")
    return group, None


def _prose_and_link_targets(item: str, document: dict[str, object]) -> tuple[str, ...]:
    words: list[str] = []
    targets: list[str] = []

    def walk(tokens: Sequence[Token]) -> None:
        for token in tokens:
            if token.type in ("text", "code_inline"):
                words.append(token.content)
            elif token.type in ("softbreak", "hardbreak"):
                words.append(" ")
            elif token.type == "link_open":
                targets.append(str(token.attrs["href"]))
            elif token.type == "image":
                targets.append(str(token.attrs["src"]))
            elif token.type == "html_inline":
                targets.append(token.content)
            walk(token.children or ())

    walk(_MARKDOWN.parseInline(item, document))
    return ("".join(words), *targets)


def _section_items(lines: Sequence[str]) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {key: [] for key in _SECTIONS}
    section: str | None = None
    level = 0
    open_item = blank = False
    for line in lines:
        heading = _HEADING.match(line)
        if heading:
            open_item = blank = False
            depth = len(heading.group(1))
            if section is not None and depth <= level:
                section = None
            named = next((key for key, (pattern, _) in _SECTIONS.items() if pattern.match(heading.group(2))), None)
            if named is not None and named != section and 2 <= depth <= 4:
                section, level = named, depth
            continue
        if section is None:
            continue
        if not line.strip():
            blank = True
            continue
        items = sections[section]
        item = _LIST_ITEM.match(line)
        if item:
            current = item.group(1).strip()
            if current:
                items.append(current)
            open_item, blank = bool(current), False
            continue
        if open_item and (not blank or line[:1].isspace()):
            items[-1] = f"{items[-1]} {line.strip()}"
        elif _SECTIONS[section][1]:
            items.append(line.strip())
            open_item = True
        else:
            open_item = False
        blank = False
    return sections


def parse_intake(
    body: str, labels: Collection[str], *, head: str | None = None, issue: IntakeIssue | None = None,
) -> IntakeTemplate:
    """The ticket's intake template fields and what is wrong with them."""
    body = _LONG_RUN.sub(lambda run: run[0][:40], body or "")
    lines = _unfenced(body)
    defects: list[Defect] = []
    criteria: list[str] = []
    ops: list[str] = []
    qa: list[QaCriterion] = []
    sections = _section_items(lines)
    for item in sections["criteria"]:
        tagged = _OPS_TAG.match(item)
        tag = None if tagged else qa_tag(item)
        if tagged:
            ops.append(item[tagged.end():].strip())
        elif tag is None and _OPS_ACTION.search(item):
            ops.append(item)
        else:
            criteria.append(item)
            if tag is not None:
                qa.append(tag)
    if not criteria:
        defects.append(Defect(
            "no-criteria",
            "no builder acceptance criteria: add an `## Acceptance criteria` section "
            "with at least one item the builder can meet",
        ))
    document: dict[str, object] = {}
    BLOCK_MARKDOWN.parse(body, document)
    warnings: list[str] = []
    for item in criteria:
        texts = _prose_and_link_targets(item[:CRITERION_LINT_LIMIT], document)
        if any(pattern.search(_COMMENT_PERMALINK.sub(" ", text)) for text in texts for pattern in _OTHER_PRS):
            defects.append(Defect(
                "other-prs-criterion",
                f"criterion about other PRs' state ({item!r}): move PR order into "
                "`Blocked by` / `Conflicts with` lines",
            ))
        unbounded = _UNBOUNDED.search(texts[0])
        if unbounded and not sections["out_of_scope"]:
            warnings.append(
                f"criterion {item!r} says {unbounded.group(0)!r} with no `Out of scope` section: "
                "add one to bound it, or narrow the criterion"
            )
    risk_text = _field(lines, _RISK_LINE)
    risk = risk_text.lower() if risk_text and risk_text.lower() in ("low", "high") else None
    source = "Risk line" if risk else None
    if any(label.lower() == RISK_HIGH_LABEL for label in labels) and risk != "high":
        risk, source = "high", "risk:high label"
    if risk_text is None or risk_text.lower() not in ("low", "high"):
        defects.append(Defect("no-risk", "no `Risk: low` or `Risk: high` line"))
    plan_text = (_field(lines, _PLAN_LINE) or "").lower()
    plan_first = {"yes": True, "no": False}.get(plan_text)
    if plan_first is None:
        defects.append(Defect("no-plan-first", "no `Plan first: yes` or `Plan first: no` line"))
    depends = _field(lines, _DEPENDS_LINE) or None
    if depends is None:
        defects.append(Defect("no-depends-on", "no `Depends on:` line (`Depends on: none` is fine)"))
    ticket_type = _field(lines, _TYPE_LINE)
    if ticket_type is not None and ticket_type not in TICKET_TYPES:
        valid = ", ".join(f"`{name}`" for name in TICKET_TYPES)
        defects.append(Defect("bad-type", f"`Type: {ticket_type}` is not one of {valid} (no line means feature)"))
        ticket_type = None
    target_branch, target_defect = _target_branch(lines, head)
    review_group, group_defect = _review_group(lines, target_branch, issue)
    if target_defect is not None:
        defects.append(target_defect)
    elif group_defect is not None:
        defects.append(group_defect)
    design_refs, design_defects = _design_refs(_design_ref_value(lines))
    defects.extend(design_defects)
    journeys, bad = parse_features(_field(lines, _FEATURES_LINE))
    qa_criteria = tuple(qa)
    defects.extend(Defect(code, reason) for code, reason in problems(journeys, bad, qa_criteria))
    return IntakeTemplate(
        criteria=tuple(criteria),
        ops_criteria=tuple(ops),
        risk=risk,
        risk_source=source,
        plan_first=plan_first,
        depends_on=depends,
        ticket_type=ticket_type,
        journeys=journeys,
        qa_criteria=qa_criteria,
        defects=tuple(defects),
        assumed_environment=tuple(sections["assumed_environment"]),
        out_of_scope=tuple(sections["out_of_scope"]),
        warnings=tuple(warnings),
        target_branch=target_branch,
        review_group=review_group,
        design_refs=design_refs,
        goal=tuple(sections["goal"]),
    )


@dataclass(frozen=True)
class IssueRecord:
    number: int
    state: str
    reason: str | None
    body: str
    author: str | None = None
    assignees: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntakeIssue:
    """One ticket an intake source reports as carrying the project's signal."""

    repo: str
    tracker: str  # "github" or "linear"
    key: str  # the GitHub issue number or the Linear identifier
    title: str
    body: str
    labels: tuple[str, ...]
    created_at: float
    applied_by: str | None  # who applied the label, or moved the issue to the state
    url: str | None = None
    linear_id: str | None = None
    branch: str | None = None  # Linear's gitBranchName
    priority: int | None = None  # Linear priority (1 is Urgent)
    # Linear blocks relations naming this issue: (blocker identifier, state type).
    blocked_by: tuple[tuple[str, str | None], ...] = ()
    linear_project: str | None = None
    assignee: str | None = None  # the Linear assignee's user id
    assignees: tuple[str, ...] = ()  # GitHub logins
    applied_at: float | None = None  # GitHub's time for the event applied_by comes from
    author: str | None = None  # the GitHub login that wrote the issue

    parent_identifier: str | None = None
    parent_branch: str | None = None

    @property
    def urgent(self) -> bool:
        return (
            any(label.lower() in URGENT_LABELS for label in self.labels)
            or self.priority == LINEAR_URGENT_PRIORITY
        )

    @property
    def bug(self) -> bool:
        return any(label.lower() in BUG_LABELS for label in self.labels)


def _ticket_name(issue: IntakeIssue) -> str:
    return issue.key if issue.tracker == "linear" else f"#{issue.key}"


def _without_ci_directives(text: str) -> str:
    return CI_SKIP_DIRECTIVE.sub(lambda match: f"({match.group(0)[1:-1]})", text)


def _start_commit_message(issue: IntakeIssue) -> str:
    subject = f"Start {_ticket_name(issue)}: {_without_ci_directives(issue.title)}"[:200]
    return f"{subject}\n\n\nskip-checks: true"


def _pull_title(issue: IntakeIssue) -> str:
    title = _without_ci_directives(" ".join(issue.title.split()))
    return initial_pr_title(issue.repo, _ticket_name(issue), title)


def _stack_line(parent: StackParent) -> str:
    return f"Stacked on #{parent.pr}. Merge #{parent.pr} first."


def _pull_body(issue: IntakeIssue, parent: StackParent | None = None) -> str:
    lines = [f"Fixes {_ticket_name(issue)}", ""]
    if issue.url:
        lines.append(f"Ticket: {issue.url}")
    if parent is not None:
        lines.append(_stack_line(parent))
    lines.append(
        "Opened by the factory feeder from the ticket's intake signal. The builder "
        "pushes the work here; the brief and go handoffs are on the ticket."
    )
    return "\n".join(lines) + "\n"


def _bare_author(author: str) -> str:
    """A comment author or trust key without the poller's `linear:` prefix."""
    return author.removeprefix("linear:")


_BRIEF_START_LINE = re.compile(r"^- Start: (?P<state>building|planning)(?: \((?P<why>.*)\))?$")


def _existing_comment(
    comments: Sequence[Comment],
    kind: str,
    authors: frozenset[str],
    *,
    preferred_id: str | None = None,
) -> Comment | None:
    first: Comment | None = None
    for item in comments:
        if _bare_author(item.author) not in authors:
            continue
        try:
            fields = parse_comment(item.body).as_dict()
        except HandoffError:
            continue
        if (
            fields.get("kind") == kind
            and fields.get("from") == ORCHESTRATOR
            and fields.get("role") == "orchestrator"
        ):
            if preferred_id is not None and item.id == preferred_id:
                return item
            if first is None:
                first = item
    return first


def _existing_decision(
    brief_comment: Comment | None,
    go_comment: Comment | None,
    *,
    state: str,
    risk: str,
    main_fix: bool,
) -> tuple[str, str, bool]:
    resolved_state: str | None = None
    resolved_risk: str | None = None
    resolved_main_fix: bool | None = None
    if brief_comment is not None:
        handoff = parse_comment(brief_comment.body)
        brief_risk = handoff.as_dict().get("risk")
        if brief_risk in ("low", "high"):
            resolved_risk = brief_risk
        for line in handoff.body.splitlines():
            if line.startswith("#"):
                break
            match = _BRIEF_START_LINE.fullmatch(line)
            if match:
                resolved_state = match.group("state")
                resolved_main_fix = (
                    match.group("why") == "it is a main-fix ticket, so it starts building"
                )
                break
    if go_comment is not None:
        go_fields = parse_comment(go_comment.body).as_dict()
        if resolved_state is None and go_fields.get("state") in ("building", "planning"):
            resolved_state = go_fields["state"]
        if resolved_risk is None and go_fields.get("risk") in ("low", "high"):
            resolved_risk = go_fields["risk"]
    return (
        resolved_state or state,
        resolved_risk or risk,
        resolved_main_fix if resolved_main_fix is not None else main_fix,
    )


def _fence(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _workers_line(config: FactoryConfig) -> str:
    if config.routing is None:
        return f"- Builder: {config.builder_harness}; reviewer: {config.reviewer_harness}"
    budget = f"`{config.routing.budget}` routing budget" if config.routing.budget else "routing slots"
    return (
        f"- Workers: the {budget} picks the builder and reviewer at dispatch, "
        "so each job's own brief names its worker. "
        f"Fallback defaults, not an assignment: builder {config.builder_harness}, "
        f"reviewer {config.reviewer_harness}."
    )


def _brief(
    issue: IntakeIssue,
    context: FactoryContext,
    *,
    number: int,
    branch: str,
    base: str,
    risk: str,
    state: str,
    visible: bool,
    template: IntakeTemplate = IntakeTemplate(),
    qa: QaPlan | None = None,
    parent: StackParent | None = None,
    plan_mode: PlanMode | None = None,
    touches: Collection[str] = (),
) -> str:
    config = context.config
    stacked = f" (stacked on #{parent.pr} at `{parent.sha}`)" if parent is not None else ""
    body = issue.body.strip() or "(the ticket has no body)"
    if len(body) > BODY_LIMIT:
        body = body[:BODY_LIMIT] + f"\n[cut at {BODY_LIMIT} characters]"
    fence = _fence(body)
    if is_main_fix(issue.labels):
        why = "it is a main-fix ticket, so it starts building"
    elif state == "planning" and template.plan_first:
        why = "the ticket says Plan first: yes"
    elif state == "planning" and risk == "high":
        why = "the ticket is high risk, so it starts with a full plan"
    else:
        scope = plan_scope(issue.body, touches)
        if scope.declared:
            unit = "expected write" if scope.total == 1 else "expected writes"
        else:
            unit = "path in the ticket" if scope.total == 1 else "paths in the ticket"
        why = f"{scope.total} {unit}, {scope.production} in production code"
    source = template.risk_source if template.risk == risk else None
    warnings = (
        *template.warnings,
        *ui_surface_warnings(
            issue.body,
            touches,
            config.qa.paths if config.qa else (),
            template.qa_criteria,
        ),
    )
    sections: list[str] = []
    if template.review_group:
        sections.append(
            f"- Review group {template.review_group} integrates on `{base}`. Keep fixes and required proof on this PR. "
            "Link separate work to the source ticket and group. Leave integration to the operator."
        )
    for title, items in (
        ("Acceptance criteria", template.criteria),
        ("Assumed environment", template.assumed_environment),
        ("Out of scope", template.out_of_scope),
        ("Design reference", template.design_refs),
        ("Intake warnings", warnings),
        ("Ops step (operator action, not the builder's)", template.ops_criteria),
    ):
        if items:
            sections += ["", f"### {title}", *(f"- {item}" for item in items)]
    if qa is not None:
        sections += ["", *qa.render()]
    prose = re.sub(r"^(#{1,5}) ", r"#\1 ", context.body.strip(), flags=re.MULTILINE)
    text = "\n".join(
        [
            f"**Brief for {_ticket_name(issue)}: {' '.join(issue.title.split())[:180]}** (factory feeder)",
            "",
            f"- Goal: {' '.join(issue.title.split())[:180]}",
            f"- Ticket: {issue.url or _ticket_name(issue)}",
            f"- PR: #{number} on branch `{branch}` off `{base}`{stacked}",
            f"- Risk: {risk} (from the ticket's {source or 'intake record'})",
            *([f"- Type: {template.ticket_type}"] if template.ticket_type else []),
            f"- Start: {state} ({why})",
            *([f"- Plan mode: {plan_mode}"] if plan_mode in ("light", "full") else []),
            _workers_line(config),
            "- Questions: the chat that filed this ticket was its questions step. "
            "Post a questions handoff if a product call is still open.",
            *sections,
            "",
            "### Ticket",
            fence,
            body,
            fence,
            "",
            f"{FACTORY_MD_HEADING}`{config.base_branch}`)",
            prose or "(no prose sections)",
        ]
    )
    return format_comment(
        Handoff(
            fields=(("kind", "brief"), ("from", ORCHESTRATOR), ("role", "orchestrator"), ("risk", risk)),
            body=text,
        ),
        visible=visible,
    )


HELD_MARKER = "<!-- factory-feeder-held -->"


def held_note(reason: str) -> str:
    return (
        f"Factory feeder: this PR is held and has no go yet: {reason}. The feeder posts the go "
        f"when that clears; nothing needs doing on this PR until then.\n\n{HELD_MARKER}"
    )


def _go(issue: IntakeIssue, *, state: str, risk: str, number: int, visible: bool) -> str:
    return format_comment(
        Handoff(
            fields=(
                ("kind", "go"),
                ("from", ORCHESTRATOR),
                ("role", "orchestrator"),
                ("risk", risk),
                ("state", state),
            ),
            body=f"Go: {state} {_ticket_name(issue)} on PR #{number}. Opened by the factory feeder.",
        ),
        visible=visible,
    )
