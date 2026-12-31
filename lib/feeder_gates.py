"""Feeder gates: `Blocked by`, `Depends on`, `Touches:` and `Conflicts with` lines (issue #156).

A ticket that carries its project's intake signal is fed only once every
blocker it names is done, fewer than its project's limit of tickets in
flight hold each of its paths, and nothing in flight shares a
conflicts-with edge with it. This module parses the lines and makes every
gate decision. It does no I/O: lib/feeder.py reads the statuses and writes
the rows.

Gate lines are explicit. A gate line is one whole line, outside fenced code,
that starts (after an optional list marker and `**`) with `Blocked by`,
`Depends on`, `Conflicts with` or `Touches:`. A `Depends on` line is a
`Blocked by` line under the intake template's name for it (#205). Refs on a
`Blocked by`, `Depends on` or `Conflicts with` line are `#N` (the ticket's
own repo; `PR #N` counts), `owner/repo#N` and GitHub issue or pull URLs.
Paths on a `Touches:` line split on commas and spaces. Prose is never read: a ref on the next line does not count.

A `Touches:` path that matches the project's factory.md `shared_paths`
(issue #261) never causes a collision wait; a `Conflicts with` edge still
holds.

A `Requires:` line (issue #7728) names the host capabilities a build or fix of
the ticket needs, such as `docker`, on top of any factory.md `capabilities`
rule. A word the factory has no probe for is ignored. It gates no feed.

Up to the project's factory.md `feeder.max_holders_per_path` tickets may
hold colliding paths at once (issue #269). The limit is counted on both
sides of a collision, so a held directory never gets more holders than the
limit either. A path matching `feeder.exclusive_paths` keeps one holder,
and a `Conflicts with` edge always does.

A `Conflicts with` edge that names a split parent's issue or PR also names
every descendant that trusted split lineage records (issue #6454). Lineage
widens conflict identity only: path caps and the self check still see a
ticket's own issue and PR, and a ticket naming its own ancestor matches
nothing through it, so siblings never chain. A child of a split that is still
filing (its body carries that split's marker) waits until its lineage row is
recorded, since GitHub sees the intake label before the row is written.

Stop the line (issue #1025): while a check on the base branch that matches
the project's factory.md `feeder.required_checks` is red on its latest
completed run, or that read fails, no ticket whose feed has not begun starts,
except one labelled factory:main-fix. A begun feed goes on.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Literal

from markdown_it import MarkdownIt
from markdown_it.common import html_re
from markdown_it.rules_block import StateBlock, reference
from markdown_it.rules_inline import StateInline, html_inline, image

from lib.factory_md import HOST_CAPABILITIES
from lib.hold import glob_matches, glob_can_match_under

if TYPE_CHECKING:
    from lib.verified_dependency import VerifiedDependencyResult

Tracker = Literal["github", "linear"]

ATTENTION_CYCLE = "blocker-cycle"
ATTENTION_CLOSED = "blocker-closed"
ATTENTION_MISSING = "blocker-missing"
ATTENTION_CRITICAL_PATH = "critical-path-blocker"
ATTENTION_IDLE_BLOCKED = "idle-blocked-ready"
WAIT_REASONS = (ATTENTION_CYCLE, ATTENTION_CLOSED, ATTENTION_MISSING)
ATTENTION_REASONS = (*WAIT_REASONS, ATTENTION_CRITICAL_PATH, ATTENTION_IDLE_BLOCKED)

FILE_PATH = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w-][\w.-]*\.(?:py|md|mmd|yml|yaml|json|toml|ini|cfg|txt|"
    r"sh|sql|ts|tsx|js|jsx|mjs|css|scss|html|go|rs|rb|java|kt|swift|tla|svg))(?![\w/-])"
)

LINK_REFERENCES_MAX = 20


def _limited_reference(state: StateBlock, start_line: int, end_line: int, silent: bool) -> bool:
    read = state.env.get("reference_count", 0)
    if read >= LINK_REFERENCES_MAX or not reference(state, start_line, end_line, silent):
        return False
    state.env["reference_count"] = read + 1
    return True


def limit_references(markdown: MarkdownIt) -> MarkdownIt:
    """Read a text's first LINK_REFERENCES_MAX link reference definitions and leave the
    rest as prose: the parser rereads the whole paragraph for each one."""
    markdown.block.ruler.at("reference", _limited_reference)
    return markdown


BLOCK_MARKDOWN = limit_references(MarkdownIt("commonmark"))
BLOCK_MARKDOWN.core.ruler.disable("inline")
_RAW_TEXT_ELEMENT = re.compile(
    r"<(script|style|textarea)(?:\s[^>]*)?>[\s\S]*?(?:</\1\s*>|$)",
    re.IGNORECASE,
)
_RAW_HTML_NON_COMMENT = re.compile(
    f"(?:{html_re.open_tag}|{html_re.close_tag}|{html_re.processing}|{html_re.declaration}|{html_re.cdata})"
)
_GATE_LINE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:(?:\*\*|__)\s*)?"
    r"(?P<kind>blocked\s+by|depends\s+on|conflicts\s+with|touches|requires)\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_LEAD = re.compile(r"^[\s:*_]*")
_REF = re.compile(
    r"https?://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/(?:issues|pull)/(?P<url_number>\d+)"
    r"|(?<![\w/.-])(?P<repo>[\w.-]+/[\w.-]+)#(?P<number>\d+)"
    r"|(?<![\w/&#])#(?P<local>\d+)",
    re.IGNORECASE,
)
_MAX_REF_DIGITS = 18
_PATH_LEAD = "`'\"([<*"
_PATH_TRAIL = "`'\")]>,;:.!?*"
_PATH_WORDS = frozenset({"and", "or", "&"})
_PARENS = re.compile(r"\([^)]*\)")
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")
_BOLD = re.compile(r"(?<![\w*/])\*\*(?=[^\s*/])(.*?\S)\*\*(?![\w*/])")
_LABEL_CLOSE = re.compile(r"^(?:[*_]+(?=\s|$)|\*\*(?=[^\s*/]))")
_QUOTE_EMPHASIS = re.compile(r"^\*+(?=[`'\"])|(?<=[`'\"])\*+$")
_EXTENSIONLESS_FILES = frozenset({
    "makefile", "dockerfile", "procfile", "justfile", "vagrantfile",
    "gemfile", "rakefile", "brewfile", "caddyfile",
    "license", "readme", "changelog", "codeowners",
})
_LINEAR_DONE = "completed"
_LINEAR_UNFINISHED = "canceled"
MAIN_FIX_LABEL = "factory:main-fix"


@dataclass(frozen=True, order=True)
class Ref:
    """A ticket or PR a gate line names, or a candidate itself.

    GitHub: repo is owner/repo lowercased, key the number as text.
    Linear: repo is the project's repo lowercased, key the identifier.
    """

    tracker: Tracker
    repo: str
    key: str

    def label(self, home: str) -> str:
        if self.tracker == "linear":
            return self.key
        if self.repo == home.lower():
            return f"#{self.key}"
        return f"{self.repo}#{self.key}"

    def sort_key(self) -> tuple[str, str, int, str]:
        number = int(self.key) if self.key.isdigit() else -1
        return (self.tracker, self.repo, number, self.key)


def github_ref(repo: str, number: int | str) -> Ref:
    return Ref("github", repo.lower(), str(int(number)))


@dataclass(frozen=True)
class GateLines:
    blocked_by: frozenset[Ref] = frozenset()
    touches: frozenset[str] = frozenset()
    conflicts_with: frozenset[Ref] = frozenset()
    requires: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.blocked_by or self.touches or self.conflicts_with or self.requires)


def stacked_lines(lines: GateLines, parent: frozenset[Ref]) -> GateLines | None:
    """A stacked ticket's lines without its stack parent's blocker; None when
    no blocker names the parent (issue #1449)."""
    named = lines.blocked_by & parent
    if not named:
        return None
    return replace(lines, blocked_by=lines.blocked_by - named)


def _code_lines(text: str) -> set[int]:
    return {
        index
        for token in BLOCK_MARKDOWN.parse(text)
        if token.type in ("fence", "code_block") and token.map
        for index in range(*token.map)
    }


def unfenced_lines(body: str) -> Iterator[str]:
    text = re.sub(r"\r\n?", "\n", body or "")
    code = _code_lines(text)
    for index, line in enumerate(text.split("\n")):
        if index not in code:
            yield line


def _record_html_inline(state: StateInline, silent: bool) -> bool:
    start, count = state.pos, len(state.tokens)
    if not html_inline(state, silent):
        return False
    if not silent and len(state.tokens) > count and state.tokens[-1].type == "html_inline":
        base = state.env["base"]
        state.env["spans"].append((base + start, base + state.pos, state.tokens[-1].content))
    return True


def _offset_image_alt(state: StateInline, silent: bool) -> bool:
    if silent:
        return image(state, silent)
    base = state.env["base"]
    state.env["base"] = base + state.pos + 2
    try:
        return image(state, silent)
    finally:
        state.env["base"] = base


_INLINE_COMMENTS = MarkdownIt("commonmark").disable("emphasis")
_INLINE_COMMENTS.inline.ruler.at("html_inline", _record_html_inline)
_INLINE_COMMENTS.inline.ruler.at("image", _offset_image_alt)


def _strip_raw_html_comments(
    text: str, *, in_comment: bool, origins: list[int] | None = None
) -> tuple[str, bool]:
    out: list[str] = []

    def keep(chunk: str, at: int) -> None:
        out.append(chunk)
        if origins is not None:
            origins.extend(range(at, at + len(chunk)))

    length = len(text)
    pos = 0
    if in_comment:
        end = text.find("-->")
        if end == -1:
            return "", True
        pos = end + 3
        in_comment = False
    while pos < length:
        if text[pos] == "<":
            if text.startswith("<!--", pos):
                end = text.find("-->", pos + 2)
                if end == -1:
                    return "".join(out), True
                pos = end + 3
                continue
            raw_elem = _RAW_TEXT_ELEMENT.match(text, pos)
            if raw_elem is not None:
                pos = raw_elem.end()
                continue
            non_comment = _RAW_HTML_NON_COMMENT.match(text, pos)
            if non_comment is not None:
                keep(non_comment.group(0), pos)
                pos = non_comment.end()
                continue
        keep(text[pos], pos)
        pos += 1
    return "".join(out), in_comment


def _strip_inline_html_comments(
    text: str, references: object, *, in_comment: bool, origins: list[int] | None = None
) -> tuple[str, bool]:
    spans: list[tuple[int, int, str]] = []
    env: dict[str, object] = {"base": 0, "spans": spans}
    if isinstance(references, Mapping):
        env["references"] = references
    _INLINE_COMMENTS.parseInline(text, env)
    spans.sort()
    cursor = 0
    start_index = 0
    if in_comment:
        for index, (start, _end, content) in enumerate(spans):
            close = content.find("-->")
            if close != -1:
                cursor = start + close + 3
                start_index = index + 1
                in_comment = False
                break
        else:
            return "", True
    out: list[str] = []

    def keep(start: int, end: int) -> None:
        if start >= end:
            return
        out.append(text[start:end])
        if origins is not None:
            origins.extend(range(start, end))

    for start, end, content in spans[start_index:]:
        if not content.startswith("<!--") or start < cursor:
            continue
        keep(cursor, start)
        cursor = end
    keep(cursor, len(text))
    return "".join(out), False


def _locate(lines: Sequence[str], start: int, end: int, content: str) -> list[tuple[int, int] | None]:
    """Each content line's (source line, source column of its first character); None when not found.

    Markdown may expand a tab in a line's indent into spaces, so the indent need not match.
    """
    located: list[tuple[int, int] | None] = []
    row = start
    for part in content.split("\n"):
        found = None
        tails = (part, part.lstrip(" \t"))
        while found is None and row < end:
            raw = lines[row].replace("\0", "\ufffd")
            row += 1
            for candidate in (raw, raw.rstrip()):
                if any(candidate.endswith(tail) for tail in tails):
                    found = (row - 1, len(candidate) - len(part))
                    break
        if found is None:
            row = end
        located.append(found)
    return located


def _indexed_lines(
    lines: Sequence[str], token_map: Sequence[int] | None, content: str, stripped: str, origins: list[int]
) -> Iterator[tuple[int | None, str, tuple[int, ...]]]:
    if len(origins) != len(stripped):
        raise RuntimeError("gate-line strip lost track of source offsets")
    start, end = token_map if token_map else (0, len(lines))
    located = _locate(lines, start, end, content)
    line_starts = [0]
    for part in content.split("\n")[:-1]:
        line_starts.append(line_starts[-1] + len(part) + 1)
    kept = set(origins)
    offset = 0
    parts = stripped.split("\n")
    for index, line in enumerate(parts):
        if offset < len(origins):
            origin = origins[offset]
        elif origins:
            origin = origins[-1]
        else:
            origin = 0
        row = content.count("\n", 0, origin)
        place = located[row]
        if place is None:
            yield None, line, ()
        else:
            first = line_starts[row]
            last = line_starts[row + 1] - 1 if row + 1 < len(line_starts) else len(content)
            hidden = tuple(place[1] + at - first for at in range(first, last) if at not in kept)
            yield place[0], line, hidden
        offset += len(line)
        if index != len(parts) - 1:
            offset += 1


def visible_gate_entries(body: str) -> Iterator[tuple[int | None, str, tuple[int, ...]]]:
    """Each gate-parser line as (source line index, text with HTML comments removed, hidden columns).

    The hidden columns are the source line's columns that comment stripping removed. The index is
    None when the line cannot be traced to its source verbatim.
    """
    text = re.sub(r"\r\n?", "\n", body or "")
    lines = text.split("\n")
    env: dict[str, object] = {}
    tokens = BLOCK_MARKDOWN.parse(text, env)
    references = env.get("references")
    in_comment = False
    blockquote_depth = 0
    atx_heading_depth = 0
    for token in tokens:
        if token.type == "blockquote_open":
            blockquote_depth += 1
        elif token.type == "blockquote_close":
            blockquote_depth -= 1
        elif token.type == "heading_open":
            if token.markup.startswith("#"):
                atx_heading_depth += 1
        elif token.type == "heading_close":
            if token.markup.startswith("#"):
                atx_heading_depth -= 1
        elif token.type in ("fence", "code_block"):
            continue
        elif token.type == "html_block":
            origins: list[int] = []
            stripped, in_comment = _strip_raw_html_comments(
                token.content, in_comment=in_comment, origins=origins
            )
            if blockquote_depth == 0:
                yield from _indexed_lines(lines, token.map, token.content, stripped, origins)
        elif token.type == "inline":
            origins = []
            stripped, in_comment = _strip_inline_html_comments(
                token.content, references, in_comment=in_comment, origins=origins
            )
            if blockquote_depth == 0 and atx_heading_depth == 0 and stripped:
                yield from _indexed_lines(lines, token.map, token.content, stripped, origins)


def _visible_gate_lines(body: str) -> Iterator[str]:
    return (line for _index, line, _hidden in visible_gate_entries(body))


def parse_gate_lines(body: str, repo: str) -> GateLines:
    blocked: set[Ref] = set()
    touches: set[str] = set()
    conflicts: set[Ref] = set()
    requires: set[str] = set()
    for line in _visible_gate_lines(body):
        match = _GATE_LINE.match(line)
        if match is None:
            continue
        kind = " ".join(match.group("kind").lower().split())
        rest = match.group("rest")
        lead = _LEAD.match(rest)
        separator = lead.group(0) if lead else ""
        rest = rest[len(separator):]
        if kind == "touches":
            if ":" in separator:
                touches.update(path_tokens(_PARENS.sub(" ", rest)))
        elif kind == "requires":
            if ":" in separator:
                requires.update(set(re.findall(r"[a-z0-9-]+", rest.lower())) & set(HOST_CAPABILITIES))
        else:
            (conflicts if kind == "conflicts with" else blocked).update(github_refs(rest, repo))
    return GateLines(frozenset(blocked), frozenset(touches), frozenset(conflicts), frozenset(requires))


def github_refs(text: str, repo: str) -> set[Ref]:
    found: set[Ref] = set()
    for match in _REF.finditer(text):
        if match.group("url_repo"):
            owner, number = match.group("url_repo", "url_number")
        elif match.group("repo"):
            owner, number = match.group("repo", "number")
        else:
            owner, number = repo, match.group("local")
        if len(number) <= _MAX_REF_DIGITS:
            found.add(github_ref(owner, number))
    return found


def _is_path_token(token: str) -> bool:
    if not token or token.lower() in _PATH_WORDS:
        return False
    if "/" in token:
        return any(ch != "/" for ch in token)
    if "*" in token:
        return True
    if "." in token:
        return any(ch.isalnum() for ch in token)
    return token.lower() in _EXTENSIONLESS_FILES


def _token_path(token: str) -> str:
    path = token.lstrip(_PATH_LEAD).rstrip(_PATH_TRAIL)
    path = _LINE_SUFFIX.sub("", path)
    while path.startswith("./"):
        path = path[2:]
    return path if _is_path_token(path) else ""


def path_tokens(text: str) -> list[str]:
    """The paths `text` names, read token by token the way a `Touches:` line is."""
    return [path for token in re.split(r"[,\s]+", text) if (path := _token_path(token))]


def _token_globs(token: str, path: str) -> set[str]:
    """The glob `token` spells, with the outer `*` and `?` that `path` lost, and `path` itself."""
    previous = None
    while token != previous:
        previous = token
        token = token.lstrip(_PATH_LEAD.replace("*", "")).rstrip(re.sub(r"[*?]", "", _PATH_TRAIL))
        token = _QUOTE_EMPHASIS.sub("", token)
    globs = {_LINE_SUFFIX.sub("", token)}
    # `*/a.css` and `**/a.css` both read as `/a.css`, which names neither.
    return globs if path.startswith("/") else globs | {path}


def unbolded(text: str) -> str:
    return _BOLD.sub(r"\1", text)


def path_globs(text: str) -> list[str]:
    """`path_tokens`, keeping each path's outer wildcards. Pass text through `unbolded` first."""
    tokens = re.split(r"[,\s]+", text)
    return [glob for token in tokens if (path := _token_path(token)) for glob in sorted(_token_globs(token, path))]


def touches_globs(body: str) -> dict[str, set[str]]:
    """The globs behind each `Touches:` path `parse_gate_lines` reads. The key `""` holds
    those it reads no path from, such as `web*`."""
    found: dict[str, set[str]] = {}
    for line in _visible_gate_lines(body):
        match = _GATE_LINE.match(line)
        if match is None or match["kind"].lower() != "touches":
            continue
        label, colon, value = match["rest"].partition(":")
        if not colon or label.strip("*_ \t"):
            continue
        parsed = _PARENS.sub(" ", _LEAD.sub("", value)).lstrip()
        text = _PARENS.sub(" ", _LABEL_CLOSE.sub("", value))
        start = len(text) - len(parsed)
        if parsed[:1] in ("", ","):  # `_LEAD` also strips a whole first item, such as `*`.
            start = len(text[:start].rstrip())
        # NUL cannot occur in a parsed line, so it marks bold without moving any offset.
        masked = _BOLD.sub("\0\0\\1\0\0", text)
        for match in re.finditer(r"[^,\s]+", text):
            if match.end() < start:
                continue
            path = _token_path(text[max(start, match.start()):match.end()])
            token = masked[match.start():match.end()].replace("\0", "")
            if path:
                found.setdefault(path, set()).update(_token_globs(token, path))
            elif "*" in token:
                found.setdefault("", set()).update(_token_globs(token, "") - {""})
    return found


def paths_collide(first: str, second: str) -> bool:
    if first == second:
        return True
    if first.endswith("/") and second.startswith(first):
        return True
    return second.endswith("/") and first.startswith(second)


def path_matches(patterns: Iterable[str], path: str) -> bool:
    """Whether path matches a shared_paths or exclusive_paths pattern: a glob
    with hold.paths rules, where a trailing / names a directory and
    everything under it."""
    path = path.removesuffix("/")
    for pattern in patterns:
        if pattern.endswith("/"):
            directory = pattern[:-1]
            if glob_matches(directory, path) or glob_matches(directory + "/**", path):
                return True
        elif glob_matches(pattern, path):
            return True
    return False


def matches_at_or_under(patterns: Iterable[str], path: str) -> bool:
    if path_matches(patterns, path):
        return True
    if not path.endswith("/"):
        return False
    return any(
        glob_can_match_under(form, path)
        for pattern in patterns
        for form in (
            (pattern[:-1], pattern[:-1] + "/**") if pattern.endswith("/") else (pattern,)
        )
    )


class Progress(Enum):
    DONE = "done"
    OPEN = "open"
    UNFINISHED = "unfinished"
    MISSING = "missing"


@dataclass(frozen=True)
class RefStatus:
    progress: Progress
    is_pull: bool = False
    detail: str = ""
    abandoned: bool = False


def linear_status(state_type: str | None) -> RefStatus:
    if state_type == _LINEAR_DONE:
        return RefStatus(Progress.DONE)
    if state_type == _LINEAR_UNFINISHED:
        return RefStatus(Progress.UNFINISHED, detail="canceled")
    return RefStatus(Progress.OPEN)


_SOURCE_ISSUE_CLOSED = re.compile(r"source issue #\d+ closed(?: as [a-z_]+)? while PR #\d+ open")


def source_issue_closed_reason(issue: int | str, pull: int | str, reason: str | None = None) -> str:
    closed = f"closed as {reason}" if reason else "closed"
    return f"source issue #{issue} {closed} while PR #{pull} open"


def is_source_issue_closed_reason(text: str) -> bool:
    return _SOURCE_ISSUE_CLOSED.fullmatch(text) is not None


def closed_under_open_pull(issue: RefStatus | None, pull: RefStatus | None) -> bool:
    return (
        issue is not None
        and not issue.is_pull
        and issue.progress in (Progress.DONE, Progress.UNFINISHED)
        and pull is not None
        and pull.is_pull
        and pull.progress is Progress.OPEN
        and not pull.abandoned
    )


@dataclass(frozen=True)
class Wait:
    reason: str
    attention: str | None = None
    open_blockers: tuple[Ref, ...] = ()


def blocker_waits(
    gated: Mapping[Ref, GateLines],
    statuses: Mapping[Ref, RefStatus],
    *,
    verified_review_heads: Mapping[tuple[Ref, Ref], VerifiedDependencyResult] | None = None,
) -> dict[Ref, Wait]:
    """Why each gated ticket waits on its blockers; absent means it need not.

    A blocker with no status (its read failed this poll) keeps the ticket
    waiting with no flag. A cycle among gated tickets flags every member and
    feeds none; a blocker closed without finishing, or one that does not
    exist, flags the ticket.

    `verified_review_heads` is keyed by (consumer, blocker). A full
    verified-review-head result clears an open blocker for that consumer only.
    """
    cleared = {
        pair
        for pair, result in (verified_review_heads or {}).items()
        if _progress(statuses, pair[1]) is Progress.OPEN and _is_verified_review_head(result)
    }
    edges = {
        ref: sorted(
            (
                blocker
                for blocker in lines.blocked_by
                if blocker in gated
                and _progress(statuses, blocker) is not Progress.DONE
                and (ref, blocker) not in cleared
            ),
            key=Ref.sort_key,
        )
        for ref, lines in gated.items()
    }
    waits: dict[Ref, Wait] = {}
    for ref in _cyclic(edges):
        loop = " -> ".join(item.label(ref.repo) for item in _shortest_loop(ref, edges))
        waits[ref] = Wait(f"waiting on a blocker cycle: {loop}", ATTENTION_CYCLE)
    for ref, lines in gated.items():
        if ref in waits:
            continue
        parts: list[str] = []
        attention: str | None = None
        open_blockers: list[Ref] = []
        for blocker in sorted(
            lines.blocked_by, key=lambda item: (item.repo != ref.repo, item.sort_key())
        ):
            if (ref, blocker) in cleared:
                continue
            status = statuses.get(blocker)
            label = blocker.label(ref.repo)
            if status is None:
                parts.append(f"{label} (status unreadable)")
            elif status.progress is Progress.OPEN:
                parts.append(label)
                open_blockers.append(blocker)
            elif status.progress is Progress.UNFINISHED:
                parts.append(f"{label} ({status.detail or 'closed without finishing'})")
                attention = ATTENTION_CLOSED
            elif status.progress is Progress.MISSING:
                parts.append(f"{label} (not found)")
                attention = attention or ATTENTION_MISSING
        if parts:
            waits[ref] = Wait("waiting on " + ", ".join(parts), attention, tuple(open_blockers))
    return waits


def _is_verified_review_head(result: VerifiedDependencyResult) -> bool:
    return (
        result.satisfied is True
        and result.mode == "verified-review-head"
        and None not in (result.source_sha, result.base_sha, result.artifact_digest)
    )


def _progress(statuses: Mapping[Ref, RefStatus], ref: Ref) -> Progress | None:
    status = statuses.get(ref)
    return None if status is None else status.progress


def _cyclic(edges: Mapping[Ref, list[Ref]]) -> set[Ref]:
    """Every node on a cycle: Tarjan's strongly connected components."""
    index: dict[Ref, int] = {}
    low: dict[Ref, int] = {}
    stack: list[Ref] = []
    on_stack: set[Ref] = set()
    found: set[Ref] = set()
    counter = 0

    def visit(node: Ref) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for target in edges.get(node, ()):
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            component: list[Ref] = []
            while True:
                item = stack.pop()
                on_stack.discard(item)
                component.append(item)
                if item == node:
                    break
            if len(component) > 1 or node in edges.get(node, ()):
                found.update(component)

    for node in sorted(edges, key=Ref.sort_key):
        if node not in index:
            visit(node)
    return found


def _shortest_loop(start: Ref, edges: Mapping[Ref, list[Ref]]) -> list[Ref]:
    """start -> ... -> start along blocker edges, fewest steps."""
    previous: dict[Ref, Ref] = {}
    frontier = [start]
    while frontier:
        following: list[Ref] = []
        for node in frontier:
            for target in edges.get(node, ()):
                if target == start:
                    path = [node]
                    while path[-1] != start:
                        path.append(previous[path[-1]])
                    return [*reversed(path), start]
                if target not in previous:
                    previous[target] = node
                    following.append(target)
        frontier = following
    return [start, start]


@dataclass(frozen=True)
class PathPolicy:
    shared: tuple[str, ...] = ()
    exclusive: tuple[str, ...] = ()
    max_holders: int = 1


@dataclass
class Holds:
    """Paths and conflicts-with edges held by tickets in flight.

    Starts from fed tickets whose PR is still open, then grows as this poll
    selects tickets to feed, in priority order, so the earlier ticket keeps
    a contested path.
    """

    held: list[tuple[Ref, frozenset[Ref], GateLines, str]] = field(default_factory=list)
    policies: Mapping[str, PathPolicy] = field(default_factory=dict)
    lineage: Mapping[Ref, frozenset[Ref]] = field(default_factory=dict)
    unrecorded: frozenset[Ref] = frozenset()

    def conflict_aliases(self, ref: Ref) -> frozenset[Ref]:
        return self.lineage.get(ref, frozenset())

    def take(
        self, holder: Ref, aliases: Iterable[Ref], lines: GateLines, note: str = "conflicts with it"
    ) -> None:
        self.held.append((holder, frozenset({holder, *aliases}), lines, note))

    def alias(self, holder: Ref, name: Ref) -> None:
        self.held = [
            (ref, names | {name} if ref == holder else names, lines, note)
            for ref, names, lines, note in self.held
        ]

    def drop(self, holder: Ref) -> None:
        self.held = [item for item in self.held if item[0] != holder]

    def collision(self, ref: Ref, lines: GateLines, aliases: Iterable[Ref] = ()) -> Wait | None:
        """Why ref waits on a holder; aliases are other refs it goes by (its PR)."""
        if ref in self.unrecorded:
            return Wait("waiting on its split lineage record")
        own = frozenset({ref, *aliases})
        policy = self.policies.get(ref.repo, PathPolicy())
        for holder, names, held, note in self.held:
            if names & own:
                continue
            for path in sorted(lines.touches) if holder.repo == ref.repo else ():
                if path_matches(policy.shared, path):
                    continue
                for other in sorted(held.touches):
                    if path_matches(policy.shared, other) or not paths_collide(path, other):
                        continue
                    longer = path if len(path) >= len(other) else other
                    exclusive = matches_at_or_under(policy.exclusive, longer)
                    limit = 1 if exclusive else policy.max_holders
                    groups = ({holder},) if limit == 1 else (
                        self._holders_on(ref.repo, own, path, policy),
                        self._holders_on(ref.repo, own, other, policy),
                    )
                    for group in groups:
                        if len(group) >= limit:
                            return Wait(
                                f"waiting on file {longer} held by {labels(group, ref.repo)}"
                            )
            ancestors = self.conflict_aliases(ref)
            theirs = self.conflict_aliases(holder)
            if (
                lines.conflicts_with & names
                or own & held.conflicts_with
                or (lines.conflicts_with - ancestors) & theirs
                or ancestors & (held.conflicts_with - theirs)
            ):
                return Wait(f"waiting on {holder.label(ref.repo)} ({note})")
        return None

    def co_holders(self, ref: Ref, lines: GateLines) -> dict[str, tuple[Ref, ...]]:
        """The other holders of each of ref's paths that are not shared."""
        own = frozenset({ref})
        policy = self.policies.get(ref.repo, PathPolicy())
        found: dict[str, tuple[Ref, ...]] = {}
        for path in sorted(lines.touches):
            if path_matches(policy.shared, path):
                continue
            group = self._holders_on(ref.repo, own, path, policy)
            if group:
                found[path] = tuple(sorted(group, key=Ref.sort_key))
        return found

    def _holders_on(
        self, repo: str, own: frozenset[Ref], path: str, policy: PathPolicy
    ) -> set[Ref]:
        return {
            holder
            for holder, names, held, _note in self.held
            if holder.repo == repo
            and not names & own
            and any(
                paths_collide(path, other) and not path_matches(policy.shared, other)
                for other in held.touches
            )
        }


def labels(refs: Iterable[Ref], home: str) -> str:
    return ", ".join(item.label(home) for item in sorted(refs, key=Ref.sort_key))


def is_main_fix(labels: Collection[str]) -> bool:
    return MAIN_FIX_LABEL in {label.lower() for label in labels}


def line_stop(stop: Wait | None, labels: Collection[str]) -> Wait | None:
    """Why a new ticket waits on its base's red or unreadable CI. A
    factory:main-fix ticket never waits."""
    return None if is_main_fix(labels) else stop
