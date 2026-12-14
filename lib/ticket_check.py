"""Read-only preview of what the feeder will do with a ticket draft (#4867, P00-07B).

Composes parse_intake, parse_gate_lines, and plan_mode_for without network calls,
dispatch, disk I/O, or fixture-existence checks.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib.evidence.criteria import TEXT_LIMIT, criteria_evidence
from lib.factory_md import FactoryConfig
from lib.feeder.gates import PlanMode, plan_mode_for
from lib.feeder.template import BODY_LIMIT, parse_intake, ui_surface_warnings
from lib.feeder_gates import Progress, Ref, github_refs, is_main_fix, linear_status, parse_gate_lines
from lib.journeys import NO_VERIFY, FeatureMap, Journey, map_problems, qa_tag

CriterionOwner = Literal["review", "qa", "operator"]
FindingSeverity = Literal["error", "warning"]
StartState = Literal["building", "planning"]

TITLE_LIMIT = 180
CRITERIA_TEXT_LIMIT = TEXT_LIMIT

_MARKDOWN = MarkdownIt("commonmark").enable("strikethrough")
_AC_PREFIX = re.compile(r"^(ac-\d+)\s*:\s*", re.IGNORECASE)

_DEFECT_FIELD: dict[str, str] = {
    "no-criteria": "Acceptance criteria",
    "other-prs-criterion": "Acceptance criteria",
    "no-risk": "Risk",
    "no-plan-first": "Plan first",
    "no-depends-on": "Depends on",
    "bad-type": "Type",
    "bad-target-branch": "Target branch",
    "stack-without-depends": "Depends on",
    "bad-design-ref": "Design ref",
    "features-unknown": "Features",
    "features-exists": "Features",
    "features-no-verify": "Features",
    "qa-no-features": "Features",
    "features-unbound": "Acceptance criteria",
}

_HEADER_NAMES: dict[str, str] = {
    "risk": "Risk",
    "plan first": "Plan first",
    "depends on": "Depends on",
    "blocked by": "Blocked by",
    "conflicts with": "Conflicts with",
    "touches": "Touches",
    "type": "Type",
    "target branch": "Target branch",
    "features": "Features",
    "design ref": "Design ref",
}

_HEADER_LINE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?"
    r"(?P<open>\*\*|__)?\s*"
    r"(?P<kind>risk|plan\s+first(?:\s*\(yes\s*/\s*no\))?|depends\s+on|blocked\s+by|"
    r"conflicts\s+with|touches|type|target\s+branch|features|design\s+ref)"
    r"(?:\s*(?P<close>\*\*|__))?"
    r"(?:"
    r"\s*(?P<colon>:)(?(open)(?(close)|(?P<after>(?P=open))?))\s*(?P<colon_val>.*)"
    r"|\s+(?P<bare_val>.*)"
    r")$",
    re.IGNORECASE,
)
_WRAPPED_EMPHASIS = re.compile(r"^(\*\*|__)(?P<inner>.+)\1$")
_STANDALONE_NONE = re.compile(r"^[`'\"]?none[`'\"]?\.?$", re.IGNORECASE)
_LINEAR_KEY = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")
_URL_BODY = r"https?://[^\s,;()\[\]<>`'\"]+"
_URL_CANDIDATE = re.compile(_URL_BODY, re.IGNORECASE)
_URL_TRAIL = ".:!?*_~"
_GH_ISSUE_URL_PREFIX = re.compile(
    r"^https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/",
    re.IGNORECASE,
)
_GH_ISSUE_URL = re.compile(
    r"^https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/(?P<num>\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_LINEAR_ISSUE_URL = re.compile(
    r"^https?://linear\.app/[^/\s()]+/issue/[A-Z][A-Z0-9]*-\d+(?:[/?#].*)?$",
    re.IGNORECASE,
)
_MD_LINK = re.compile(
    rf"\[(?P<label>[^\]\n]*)\]\(\s*<?(?P<url>{_URL_BODY})>?"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)",
    re.IGNORECASE,
)
_GATE_ENTRY_PART = re.compile(
    rf"{_MD_LINK.pattern}"
    r"|\([^()\n]*\)"
    r"|(?P<delim>[,;]+|\s+(?:and|or|&)\s+)",
    re.IGNORECASE,
)
_EDGE_CONJUNCTION = re.compile(
    r"^(?:(?:and|or|&)\s+)+|(?:\s+(?:and|or|&))+$",
    re.IGNORECASE,
)
_VALID_HASH_REF = re.compile(r"^(?:[\w.-]+/[\w.-]+)?#\d{1,18}$")
_OVERSIZED_HASH_REF = re.compile(r"^(?:[\w.-]+/[\w.-]+)?#\d{19,}$")
_HASH_ENTRY = re.compile(
    r"(?:(?:(?:open|draft)\s+)?(?:PRs?|pull\s+requests?|issues?)\s+)?[^\s,;()\[\]]*#[^\s,;()\[\]]*",
    re.IGNORECASE,
)
_SCHEMELESS_REF_URL = re.compile(
    r"^(?:(?:www\.)?(?:github\.com|linear\.app)/|[\w.-]+/[\w.-]+/(?:issues|pull)/)",
    re.IGNORECASE,
)
_PREFIXED_NUMBER_REF = re.compile(
    r"(?:^|(?<=[\s,;()\[\]]))[`'\"*_~<]*"
    r"(?P<ref>"
    r"(?:PRs?|pull\s+requests?|issues?)"
    r"(?:\s*:\s*|\s+|-|(?=\d))"
    r"(?P<target>\d[^\s,;()\[\]`'\"<>]*"
    r"(?:\s*(?:-|–|—|/|\.\.)\s*\d[^\s,;()\[\]`'\"<>]*)*)"
    r")",
    re.IGNORECASE,
)
_BARE_NUMBER_RANGE = re.compile(
    r"^(?:(?:-|–|—|/|\.\.)\s*)?\d+(?:\s*(?:-|–|—|/|\.\.)\s*\d*)*$"
)
_BARE_NUMBER_TOKEN = re.compile(r"^\d+(?:(?:-|–|—|/|\.\.)\d*)*$")
_ENTRY_LEAD = "`'\"*_~<"
_ENTRY_TRAIL = "`'\"*_~>.:!?"
_PARENS = re.compile(r"\([^)]*\)")
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")
_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_PATH_LEAD = "`'\"([<*"
_PATH_TRAIL = "`'\")]>,;:.!?*"
_PATH_WORDS = frozenset({"and", "or", "&", "none"})

_CUT_MARKER = re.compile(
    r"\[cut at \d+(?: of \d+)? characters[^\]]*\]"
    r"|\[cut \d+ characters and \d+ criteria from the end\]",
    re.IGNORECASE,
)

_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)*?\1")
_REPLACE_WITH = re.compile(r"\bREPLACE_WITH_[A-Z0-9_]+\b")
_MUSTACHE = re.compile(r"\{\{[^{}\n]+\}\}")
_BRACKET_PLACEHOLDER = re.compile(
    r"\[\s*(?:Ground\s+in\s+repo[^\]]*|TBD|TODO|FIXME|XXX"
    r"|(?:insert|fill\s+in|add|replace|placeholder)\b[^\]]*)\s*\]",
    re.IGNORECASE,
)
_WORD_PLACEHOLDER = re.compile(r"\b(?:TODO|TBD|FIXME|XXX)\b")
_ANGLE_CANDIDATE = re.compile(r"<(?![!/\s])([^<>\n]{1,64})>")

_HTML_TAGS = frozenset({
    "a", "abbr", "b", "blockquote", "br", "code", "dd", "del", "details", "div", "dl", "dt",
    "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "input", "ins", "issue", "kbd",
    "li", "mark", "ol", "p", "pre", "q", "s", "samp", "script", "section", "small", "span",
    "strong", "style", "sub", "summary", "sup", "table", "tbody", "td", "textarea", "tfoot",
    "th", "thead", "tr", "u", "ul", "var",
})
_ANGLE_PLACEHOLDER_WORDS = frozenset({
    "branch", "command", "description", "feature", "field", "file", "id", "issue", "journey",
    "key", "n", "name", "number", "output", "owner", "path", "placeholder", "pr", "ref", "repo",
    "scope", "sha", "slug", "target", "tbd", "text", "ticket", "todo", "url", "value",
})


@dataclass(frozen=True)
class CriterionPreview:
    id: str | None
    owner: CriterionOwner
    text: str
    journeys: tuple[str, ...] | None = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "owner": self.owner,
            "text": self.text,
            "journeys": None if self.journeys is None else list(self.journeys),
        }


@dataclass(frozen=True)
class TicketFinding:
    severity: FindingSeverity
    code: str
    field: str
    message: str
    value: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "severity": self.severity,
            "code": self.code,
            "field": self.field,
            "message": self.message,
        }
        if self.value is not None:
            data["value"] = self.value
        return data


@dataclass(frozen=True)
class TicketPreview:
    repo: str
    title: str | None
    risk: str | None
    risk_source: str | None
    plan_first: bool | None
    plan_mode: PlanMode
    start_state: StartState
    ticket_type: str | None
    effective_type: str
    main_fix: bool
    target_branch: str | None
    depends_on: str | None
    paths: tuple[str, ...]
    dependencies: tuple[Ref, ...]
    conflicts: tuple[Ref, ...]
    journeys: tuple[Journey, ...]
    design_refs: tuple[str, ...]
    criteria: tuple[CriterionPreview, ...]
    assumed_environment: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    defects: tuple[TicketFinding, ...]
    warnings: tuple[TicketFinding, ...]
    clipped: bool
    intake_accepted: bool
    body_length: int
    body_limit: int = BODY_LIMIT
    title_length: int | None = None
    title_limit: int = TITLE_LIMIT

    @property
    def ok(self) -> bool:
        return not self.defects

    @property
    def findings(self) -> tuple[TicketFinding, ...]:
        return (*self.defects, *self.warnings)

    @property
    def builder_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner != "operator")

    @property
    def operator_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner == "operator")

    @property
    def qa_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner == "qa")

    @property
    def review_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner == "review")

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "intake_accepted": self.intake_accepted,
            "repo": self.repo,
            "title": self.title,
            "risk": self.risk,
            "risk_source": self.risk_source,
            "plan_first": self.plan_first,
            "plan_mode": self.plan_mode,
            "start_state": self.start_state,
            "ticket_type": self.ticket_type,
            "effective_type": self.effective_type,
            "main_fix": self.main_fix,
            "target_branch": self.target_branch,
            "depends_on": self.depends_on,
            "paths": list(self.paths),
            "dependencies": [ref.label(self.repo) for ref in self.dependencies],
            "conflicts": [ref.label(self.repo) for ref in self.conflicts],
            "journeys": [{"id": j.id, "new": j.new} for j in self.journeys],
            "design_refs": list(self.design_refs),
            "criteria": [item.to_dict() for item in self.criteria],
            "assumed_environment": list(self.assumed_environment),
            "out_of_scope": list(self.out_of_scope),
            "defects": [item.to_dict() for item in self.defects],
            "warnings": [item.to_dict() for item in self.warnings],
            "clipped": self.clipped,
            "body_length": self.body_length,
            "body_limit": self.body_limit,
            "title_length": self.title_length,
            "title_limit": self.title_limit,
        }


@dataclass(frozen=True)
class _VisibleLine:
    text: str
    section: str
    in_blockquote: bool


def _strip_html_comments(text: str, *, in_comment: bool, skip_code_spans: bool = False) -> tuple[str, bool]:
    out: list[str] = []
    pos = 0
    length = len(text)
    if in_comment:
        end = text.find("-->")
        if end == -1:
            return "", True
        pos = end + 3
        in_comment = False
    while pos < length:
        if skip_code_spans and text[pos] == "`":
            run = 1
            while pos + run < length and text[pos + run] == "`":
                run += 1
            fence = "`" * run
            close = text.find(fence, pos + run)
            if close != -1:
                out.append(text[pos : close + run])
                pos = close + run
                continue
        if text.startswith("<!--", pos):
            end = text.find("-->", pos + 4)
            if end == -1:
                return "".join(out), True
            pos = end + 3
            continue
        out.append(text[pos])
        pos += 1
    return "".join(out), in_comment


def _heading_plain_text(inline: Token) -> str:
    parts: list[str] = []
    for child in inline.children or ():
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts).strip()


def _visible_lines(body: str) -> tuple[list[_VisibleLine], Mapping[str, object] | None]:
    text = re.sub(r"\r\n?", "\n", body or "")
    env: dict[str, object] = {}
    tokens = _MARKDOWN.parse(text, env)
    raw_refs = env.get("references")
    references = raw_refs if isinstance(raw_refs, Mapping) else None
    visible: list[_VisibleLine] = []
    section = "body"
    in_comment = False
    blockquote_depth = 0
    heading_level: int | None = None

    for token in tokens:
        if token.type == "blockquote_open":
            blockquote_depth += 1
        elif token.type == "blockquote_close":
            blockquote_depth = max(0, blockquote_depth - 1)
        elif token.type == "heading_open":
            heading_level = token.level
        elif token.type == "heading_close":
            heading_level = None
        elif token.type in ("fence", "code_block"):
            continue
        elif token.type == "html_block":
            stripped, in_comment = _strip_html_comments(
                token.content, in_comment=in_comment, skip_code_spans=True
            )
            for line in stripped.split("\n"):
                if line.strip():
                    visible.append(_VisibleLine(line, section, blockquote_depth > 0))
        elif token.type == "inline":
            if heading_level is not None:
                title = _heading_plain_text(token)
                if heading_level == 0 and blockquote_depth == 0 and title:
                    section = title
                continue
            stripped, in_comment = _strip_html_comments(
                token.content, in_comment=in_comment, skip_code_spans=True
            )
            for line in stripped.split("\n"):
                if line.strip():
                    visible.append(_VisibleLine(line, section, blockquote_depth > 0))
    return visible, references


def _normalize_header_name(raw: str) -> str:
    collapsed = " ".join(raw.lower().split())
    if collapsed.startswith("plan first"):
        return "Plan first"
    return _HEADER_NAMES[collapsed]


def _split_gate_entries(text: str) -> list[str]:
    entries: list[str] = []
    pos = 0
    for match in _GATE_ENTRY_PART.finditer(text):
        if match.group("delim") is None:
            continue
        chunk = _EDGE_CONJUNCTION.sub("", text[pos : match.start()].strip()).strip()
        if chunk and chunk.lower() not in ("and", "or", "&"):
            entries.append(chunk)
        pos = match.end()
    tail = _EDGE_CONJUNCTION.sub("", text[pos:].strip()).strip()
    if tail and tail.lower() not in ("and", "or", "&"):
        entries.append(tail)
    return entries


def _bare_number_tokens(text: str) -> list[str]:
    cleaned = text.strip().lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL).strip()
    if not cleaned:
        return []
    if _BARE_NUMBER_RANGE.fullmatch(cleaned):
        return [cleaned]
    parts = [part.lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL) for part in cleaned.split()]
    if parts and all(_BARE_NUMBER_TOKEN.fullmatch(part) for part in parts):
        return parts
    return []


def _looks_like_bare_gate_value(value: str) -> bool:
    if "#" in value or "github.com/" in value.lower():
        return True
    stripped_parens = _PARENS.sub(" ", value)
    if _PREFIXED_NUMBER_REF.search(stripped_parens):
        return True
    for raw in re.split(r"[\s,;()\[\]]+", value):
        token = raw.lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL)
        if token and _SCHEMELESS_REF_URL.match(token):
            return True
    entries = _split_gate_entries(stripped_parens)
    return bool(entries) and all(_bare_number_tokens(entry) for entry in entries)


def _match_header(line: str) -> tuple[str, bool, str] | None:
    match = _HEADER_LINE.match(line)
    if match is None:
        return None
    name = _normalize_header_name(match.group("kind"))
    has_colon = match.group("colon") is not None
    value = (match.group("colon_val") if has_colon else match.group("bare_val")).strip()
    open_mark = match.group("open")
    if open_mark and not (match.group("close") or match.group("after")) and value.endswith(open_mark):
        value = value[: -len(open_mark)].strip()
    wrapped = _WRAPPED_EMPHASIS.match(value)
    if wrapped is not None:
        value = wrapped.group("inner").strip()
    if not has_colon:
        if name not in ("Depends on", "Blocked by", "Conflicts with"):
            return None
        if not _looks_like_bare_gate_value(value):
            return None
    return name, has_colon, value


def _is_angle_placeholder(inner: str) -> bool:
    candidate = inner.strip()
    if not candidate or candidate[0].isdigit():
        return False
    lower = candidate.lower()
    if lower.startswith(("http://", "https://", "mailto:", "ftp://")) or "@" in candidate:
        return False
    if "=" in candidate or lower.rstrip("/") in _HTML_TAGS:
        return False
    if "|" in candidate:
        return True
    if lower in _ANGLE_PLACEHOLDER_WORDS:
        return True
    if re.fullmatch(r"[a-z0-9]+(?:[-_/][a-z0-9]+)+", lower):
        parts = re.split(r"[-_/]", lower)
        return any(part in _ANGLE_PLACEHOLDER_WORDS or part in ("your", "or") for part in parts)
    return False


def _non_link_text(
    text: str,
    *,
    is_header: bool,
    references: Mapping[str, object] | None = None,
) -> str:
    env: dict[str, object] = {}
    if references:
        env["references"] = references
    tokens = _MARKDOWN.parseInline(text, env)
    parts: list[str] = []

    def walk(children: Sequence[Token]) -> None:
        idx = 0
        total = len(children)
        while idx < total:
            token = children[idx]
            if token.type == "link_open":
                href = str(token.attrs.get("href", "")).strip()
                depth = 1
                inner: list[Token] = []
                idx += 1
                while idx < total and depth > 0:
                    cur = children[idx]
                    if cur.type == "link_open":
                        depth += 1
                    elif cur.type == "link_close":
                        depth -= 1
                        if depth == 0:
                            idx += 1
                            break
                    if depth > 0:
                        inner.append(cur)
                    idx += 1
                if href:
                    parts.append(" ")
                else:
                    parts.append("[")
                    walk(inner)
                    parts.append("]")
                continue
            if token.type == "image":
                src = str(token.attrs.get("src", "")).strip()
                parts.append(" " if src else f"[{token.content}]")
            elif token.type == "text":
                parts.append(token.content)
            elif token.type == "code_inline":
                parts.append(token.content if is_header else " ")
            elif token.type in ("softbreak", "hardbreak"):
                parts.append(" ")
            elif token.children:
                walk(token.children)
            idx += 1

    for token in tokens:
        walk(token.children or ())
    return "".join(parts)


def _placeholder_tokens(
    text: str,
    *,
    is_header: bool,
    references: Mapping[str, object] | None = None,
) -> list[str]:
    target = text if is_header else _INLINE_CODE.sub(" ", text)
    bracket_target = _non_link_text(text, is_header=is_header, references=references)
    found: list[str] = []
    for pattern, source in (
        (_REPLACE_WITH, target),
        (_MUSTACHE, target),
        (_BRACKET_PLACEHOLDER, bracket_target),
        (_WORD_PLACEHOLDER, target),
    ):
        for match in pattern.finditer(source):
            token = match.group(0).strip()
            if token not in found:
                found.append(token)
    for match in _ANGLE_CANDIDATE.finditer(target):
        if _is_angle_placeholder(match.group(1)):
            token = match.group(0)
            if token not in found:
                found.append(token)
    return found


def _mask_placeholders(text: str, tokens: Sequence[str]) -> str:
    masked = text
    for token in tokens:
        masked = re.sub(rf"(?:[\w.-]+/[\w.-]+)?#{re.escape(token)}", " ", masked)
        masked = masked.replace(token, " ")
    return masked


def _check_gate_references(
    field: str,
    has_colon: bool,
    value: str,
    *,
    repo: str,
    is_linear: bool,
    placeholders: Sequence[str],
) -> list[TicketFinding]:
    findings: list[TicketFinding] = []
    if field == "Touches":
        if not has_colon:
            return findings
        cleaned = _PARENS.sub(" ", _mask_placeholders(value, placeholders))
        for raw in re.split(r"[,\s]+", cleaned):
            token = raw.lstrip(_PATH_LEAD).rstrip(_PATH_TRAIL)
            token = _LINE_SUFFIX.sub("", token)
            if not token or token.lower() in _PATH_WORDS:
                continue
            if (
                _URI_SCHEME.match(token)
                or token[0] in "/\\"
                or ".." in re.split(r"[/\\]", token)
            ):
                findings.append(
                    TicketFinding(
                        "error",
                        "bad-reference",
                        "Touches",
                        f"`Touches:` entry `{token}` is not a repo-relative path",
                        value=token,
                    )
                )
        return findings

    if field not in ("Depends on", "Blocked by", "Conflicts with"):
        return findings

    if not value:
        if has_colon and field != "Depends on":
            findings.append(
                TicketFinding("error", "bad-reference", field, f"`{field}:` has no reference or `none`")
            )
        return findings

    if _STANDALONE_NONE.fullmatch(value):
        return findings

    masked = _mask_placeholders(value, placeholders).strip()
    if placeholders and not re.sub(r"[\s,#*_:.-]+", "", masked):
        return findings

    seen: set[str] = set()

    def _add(token: str, reason: str) -> None:
        if token not in seen:
            seen.add(token)
            findings.append(TicketFinding("error", "bad-reference", field, reason, value=token))

    def _record_url(raw_url: str) -> None:
        url = raw_url.rstrip(_URL_TRAIL)
        gh_match = _GH_ISSUE_URL.fullmatch(url)
        if gh_match is not None:
            if len(gh_match.group("num")) > 18:
                _add(url, f"`{field}:` reference `{url}` exceeds the 18-digit GitHub issue/PR limit")
            return
        if _GH_ISSUE_URL_PREFIX.match(url):
            _add(url, f"`{field}:` URL `{url}` does not end in a GitHub issue or PR number")
            return
        if is_linear and _LINEAR_ISSUE_URL.fullmatch(url):
            return
        if has_colon:
            _add(url, f"`{field}:` URL `{url}` is not a supported issue or PR reference")

    def _record_number_entry(token: str, target: str) -> None:
        if target.isdigit():
            if len(target) > 18:
                _add(token, f"`{field}:` reference `{token}` exceeds the 18-digit GitHub issue/PR limit")
            else:
                _add(
                    token,
                    f"`{field}:` entry `{token}` is missing `#` (use `#{target}` or `owner/repo#{target}`)",
                )
        else:
            _add(
                token,
                f"`{field}:` entry `{token}` is not a valid `#N` or `owner/repo#N` reference "
                "(list each issue or PR separately as `#N`)",
            )

    def _replace_md_link(match: re.Match[str]) -> str:
        _record_url(match.group("url"))
        label = match.group("label")
        return f" {label} " if "#" in label else " "

    def _replace_url(match: re.Match[str]) -> str:
        _record_url(match.group(0))
        return " "

    def _replace_prefixed_number(match: re.Match[str]) -> str:
        raw_ref = match.group("ref")
        raw_target = match.group("target")
        target = raw_target.rstrip(_ENTRY_TRAIL)
        trim = len(raw_target) - len(target)
        token = raw_ref[:-trim] if trim else raw_ref
        _record_number_entry(token, target)
        return " "

    saw_none_entry = False
    for entry in _split_gate_entries(masked):
        rest = _MD_LINK.sub(_replace_md_link, entry)
        rest = _URL_CANDIDATE.sub(_replace_url, rest)

        for raw in re.split(r"[\s,;()\[\]]+", rest):
            token = raw.lstrip("`'\"<*~").rstrip("`'\">*~.!?:")
            if not token:
                continue
            if "#" in token:
                if _OVERSIZED_HASH_REF.fullmatch(token):
                    _add(token, f"`{field}:` reference `{token}` exceeds the 18-digit GitHub issue/PR limit")
                elif not _VALID_HASH_REF.fullmatch(token):
                    _add(token, f"`{field}:` reference `{token}` is not a valid `#N` or `owner/repo#N` reference")
            elif _SCHEMELESS_REF_URL.match(token):
                _add(
                    token,
                    f"`{field}:` entry `{token}` is not a valid `#N`, `owner/repo#N`, or `https://` issue/PR URL",
                )

        remainder = _HASH_ENTRY.sub(" ", _PARENS.sub(" ", rest))
        if is_linear:
            remainder = _LINEAR_KEY.sub(" ", remainder)
        remainder = _PREFIXED_NUMBER_REF.sub(_replace_prefixed_number, remainder)

        cleaned = remainder.strip().lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL).strip()
        if cleaned.lower() == "none":
            saw_none_entry = True
            continue
        for token in _bare_number_tokens(remainder):
            if token[0] in "-–—/.":
                whole = _PARENS.sub(" ", entry).strip().lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL).strip()
                _record_number_entry(whole or token, token)
            else:
                _record_number_entry(token, token)

    has_valid_ref = bool(github_refs(masked, repo)) or (is_linear and bool(_LINEAR_KEY.search(masked)))
    if has_valid_ref and saw_none_entry and not findings:
        _add("none", f"`{field}:` mixes `none` with issue/PR references")
    if has_colon and not has_valid_ref and not findings:
        _add(
            value,
            f"`{field}:` value `{value}` contains no valid issue/PR reference (use `#N`, `owner/repo#N`, a GitHub issue/PR URL, or `none`)",
        )
    return findings


def _criteria_preview(
    builder_items: Sequence[str],
    ops_items: Sequence[str],
    journeys: tuple[Journey, ...],
) -> tuple[CriterionPreview, ...]:
    every = tuple(journey.id for journey in journeys) or None
    out: list[CriterionPreview] = []
    for position, item in enumerate(builder_items, start=1):
        prefix = _AC_PREFIX.match(item)
        criterion_id = prefix.group(1).lower() if prefix else f"ac-{position}"
        tag = qa_tag(item[prefix.end():] if prefix else item)
        if tag is None:
            out.append(CriterionPreview(id=criterion_id, owner="review", text=item, journeys=()))
        else:
            out.append(CriterionPreview(id=criterion_id, owner="qa", text=item, journeys=tag.journeys or every))
    for item in ops_items:
        out.append(CriterionPreview(id=None, owner="operator", text=item, journeys=()))
    return tuple(out)


def _known_feature_ids(
    feature_ids: Collection[str] | None,
    feature_map: FeatureMap | None,
) -> frozenset[str] | None:
    if feature_map is None and feature_ids is None:
        return None
    ids: set[str] = set()
    if feature_map is not None:
        ids.update(journey.id for journey in feature_map.journeys)
    if feature_ids is not None:
        ids.update(feature_ids)
    return frozenset(ids)


def _iter_cut_markers(visible: Sequence[_VisibleLine]) -> Iterator[tuple[str, str]]:
    for item in visible:
        match = _CUT_MARKER.search(item.text)
        if match is not None:
            yield item.section, match.group(0)


def preview_ticket(
    body: str,
    *,
    repo: str = "",
    title: str | None = None,
    labels: Collection[str] = (),
    head: str | None = None,
    factory: FactoryConfig | None = None,
    feature_ids: Collection[str] | None = None,
    feature_map: FeatureMap | None = None,
    linear_blocked_by: Sequence[tuple[str, str | None]] = (),
) -> TicketPreview:
    """Preview what the feeder will parse and decide for a ticket draft, with zero I/O."""
    template = parse_intake(body, labels, head=head)
    gates = parse_gate_lines(body, repo)

    blocked = set(gates.blocked_by)
    pending_blockers = set(gates.blocked_by)
    if linear_blocked_by:
        for key, state_type in linear_blocked_by:
            ref = Ref("linear", repo.lower(), key)
            blocked.add(ref)
            if linear_status(state_type).progress is not Progress.DONE:
                pending_blockers.add(ref)

    main_fix = is_main_fix(labels)
    plan_mode: PlanMode = (
        "none" if main_fix else plan_mode_for(body, template.plan_first, risk=template.risk or "low")
    )
    start_state: StartState = "building" if plan_mode == "none" else "planning"

    defects: list[TicketFinding] = [
        TicketFinding("error", defect.code, _DEFECT_FIELD.get(defect.code, "body"), defect.reason)
        for defect in template.defects
    ]

    map_defects: list[TicketFinding] = []
    map_warnings: list[TicketFinding] = []
    if template.journeys:
        if factory is not None and (factory.qa is None or factory.qa.verify is None):
            map_defects.append(TicketFinding("error", NO_VERIFY[0], "Features", NO_VERIFY[1]))
        else:
            known_ids = _known_feature_ids(feature_ids, feature_map)
            if known_ids is not None:
                for code, reason in map_problems(template.journeys, known_ids):
                    if code == "features-unknown" and pending_blockers:
                        blocker_labels = ", ".join(
                            ref.label(repo) for ref in sorted(pending_blockers, key=Ref.sort_key)
                        )
                        map_warnings.append(
                            TicketFinding(
                                "warning",
                                "features-unknown-pending",
                                "Features",
                                f"{reason}; conditional while waiting on {blocker_labels} "
                                "(refused at intake only if blockers finish without adding it)",
                            )
                        )
                    else:
                        map_defects.append(TicketFinding("error", code, "Features", reason))
    defects.extend(map_defects)
    intake_accepted = not template.defects and not map_defects

    warnings: list[TicketFinding] = [
        *map_warnings,
        *(
            TicketFinding("warning", "unbounded-criterion", "Out of scope", message)
            for message in template.warnings
        ),
    ]
    if factory is not None and factory.qa is not None:
        for message in ui_surface_warnings(body, gates.touches, factory.qa.paths, template.qa_criteria):
            warnings.append(TicketFinding("warning", "ui-no-design-or-qa", "Design", message))

    normalized_title = " ".join(title.split()) if title is not None else None
    title_length = len(normalized_title) if normalized_title is not None else None
    body_length = len((body or "").strip())
    clipped = False

    if title_length is not None and title_length > TITLE_LIMIT:
        clipped = True
        defects.append(
            TicketFinding(
                "error",
                "title-clipped",
                "title",
                f"ticket title is {title_length} characters, exceeding the feeder's {TITLE_LIMIT}-character limit "
                f"({title_length - TITLE_LIMIT} characters will be clipped)",
            )
        )

    body_over_limit = body_length > BODY_LIMIT
    if body_over_limit:
        clipped = True
        defects.append(
            TicketFinding(
                "error",
                "body-clipped",
                "body",
                f"ticket body is {body_length} characters, exceeding the feeder's {BODY_LIMIT}-character brief limit "
                f"({body_length - BODY_LIMIT} characters will be clipped)",
            )
        )

    evidence = criteria_evidence(
        issue_key="draft",
        issue_url=None,
        brief=None,
        issue_body=body,
        pr_body=None,
        ready_starts_review=False,
    )
    criteria_over_limit = bool(template.criteria or template.ops_criteria) and evidence.cut is not None
    if criteria_over_limit:
        clipped = True
        defects.append(
            TicketFinding(
                "error",
                "criteria-clipped",
                "Acceptance criteria",
                f"Acceptance criteria section exceeds the {CRITERIA_TEXT_LIMIT}-character evidence limit: {evidence.cut}",
            )
        )

    visible, references = _visible_lines(body)
    seen_placeholders: set[tuple[str, str]] = set()
    is_linear = factory is not None and factory.tickets == "linear"

    def _record_placeholders(
        field_name: str,
        text: str,
        *,
        is_header: bool,
        link_refs: Mapping[str, object] | None = None,
    ) -> list[str]:
        tokens = _placeholder_tokens(text, is_header=is_header, references=link_refs)
        for token in tokens:
            if (field_name, token) not in seen_placeholders:
                seen_placeholders.add((field_name, token))
                defects.append(
                    TicketFinding(
                        "error",
                        "unresolved-placeholder",
                        field_name,
                        f"`{field_name}` contains unresolved placeholder `{token}`",
                        value=token,
                    )
                )
        return tokens

    if normalized_title is not None:
        _record_placeholders("title", normalized_title, is_header=True)

    for item in visible:
        header = None if item.in_blockquote else _match_header(item.text)
        if header is not None:
            field_name, has_colon, value = header
            placeholders = _record_placeholders(field_name, value, is_header=True, link_refs=references)
            defects.extend(
                _check_gate_references(
                    field_name,
                    has_colon,
                    value,
                    repo=repo,
                    is_linear=is_linear,
                    placeholders=placeholders,
                )
            )
        else:
            _record_placeholders(item.section, item.text, is_header=False, link_refs=references)

    if not body_over_limit:
        for section, marker in _iter_cut_markers(visible):
            clipped = True
            if section.rstrip(":").strip().casefold() == "acceptance criteria" and not criteria_over_limit:
                defects.append(
                    TicketFinding(
                        "error",
                        "criteria-clipped",
                        "Acceptance criteria",
                        f"Acceptance criteria contains truncation marker `{marker}`",
                        value=marker,
                    )
                )
            else:
                defects.append(
                    TicketFinding(
                        "error",
                        "body-clipped",
                        "body",
                        f"ticket body contains truncation marker `{marker}`",
                        value=marker,
                    )
                )
            break

    return TicketPreview(
        repo=repo,
        title=title,
        risk=template.risk,
        risk_source=template.risk_source,
        plan_first=template.plan_first,
        plan_mode=plan_mode,
        start_state=start_state,
        ticket_type=template.ticket_type,
        effective_type=template.ticket_type or "feature",
        main_fix=main_fix,
        target_branch=template.target_branch,
        depends_on=template.depends_on,
        paths=tuple(sorted(gates.touches)),
        dependencies=tuple(sorted(blocked, key=Ref.sort_key)),
        conflicts=tuple(sorted(gates.conflicts_with, key=Ref.sort_key)),
        journeys=template.journeys,
        design_refs=template.design_refs,
        criteria=_criteria_preview(template.criteria, template.ops_criteria, template.journeys),
        assumed_environment=template.assumed_environment,
        out_of_scope=template.out_of_scope,
        defects=tuple(defects),
        warnings=tuple(warnings),
        clipped=clipped,
        intake_accepted=intake_accepted,
        body_length=body_length,
        body_limit=BODY_LIMIT,
        title_length=title_length,
        title_limit=TITLE_LIMIT,
    )
