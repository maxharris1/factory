"""Risk headers and SQL migration lexing for the poll source."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import NamedTuple

from lib.dispatcher import Comment, trusted_bots
from lib.handoff import HandoffError, parse_comment


ORCHESTRATOR = "grok-bot"
RISKY_PATH = re.compile(r"migration|realtime")
RISKY_CHANGE = re.compile(r"realtime|\bpublication\b|replica\s+identity", re.IGNORECASE)
SQL_SUFFIXES = (".sql", ".psql", ".pgsql")
BLOB_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _risk_header(
    comments: Sequence[Comment],
    trusted: Mapping[str, Mapping[str, frozenset[str]]],
) -> str | None:
    """#195: the risk= of the first brief or go the trusted orchestrator
    wrote. None when there is none, or that comment was edited."""
    for comment in comments:
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            continue
        if (
            "risk" in fields
            and fields["kind"] in ("brief", "go")
            and fields.get("role") == "orchestrator"
            and fields.get("from") == ORCHESTRATOR
            and ORCHESTRATOR in trusted_bots(trusted, comment.author)
        ):
            return None if comment.edited_at is not None else fields["risk"]
    return None


def _risk(
    comments: Sequence[Comment],
    trusted: Mapping[str, Mapping[str, frozenset[str]]],
) -> str:
    """The intake header's risk, else high (#68)."""
    return _risk_header(comments, trusted) or "high"


class Hunk(NamedTuple):
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    body: tuple[str, ...]


HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$", re.MULTILINE)


def _hunks(patch: str) -> list[Hunk]:
    matches = list(HUNK_HEADER.finditer(patch))
    hunks = []
    for match, end in zip(matches, [*(found.start() for found in matches[1:]), len(patch)]):
        lines = patch[match.end() : end].split("\n")[1:]
        if lines and lines[-1] == "":
            lines.pop()
        old_start, old_count, new_start, new_count, header = match.groups()
        body = tuple(line or " " for line in lines if not line.startswith("\\"))
        hunks.append(
            Hunk(
                int(old_start),
                1 if old_count is None else int(old_count),
                int(new_start),
                1 if new_count is None else int(new_count),
                header,
                body,
            )
        )
    return hunks


def _sql_patch_risk(patch: str, read_source: Callable[[], str | None]) -> bool | None:
    """#195: True when a changed line falls in a SQL statement that changes a
    realtime table, or a changed hunk shows a realtime word at all. #292: a
    patch that does not start at line 1 is lexed over the whole head file
    from `read_source`; None when that file cannot be read or does not match
    the patch."""
    hunks = _hunks(patch)
    for hunk in hunks:
        if any(line.startswith(("+", "-")) for line in hunk.body) and any(
            RISKY_CHANGE.search(text) for text in (hunk.header, *hunk.body)
        ):
            return True
    if not hunks:
        return False
    whole = not (len(hunks) == 1 and hunks[0].old_start <= 1 and hunks[0].new_start <= 1)
    if whole:
        source = read_source()
        body = None if source is None else _patch_over_source(source, hunks)
        if body is None:
            return None
    else:
        body = list(hunks[0].body)
    sides = {mark: _sql_side(body, mark) for mark in "-+"}
    before, after = (_sql_statements_risk(sides[mark], mark, whole=whole)[1] for mark in "-+")
    also_changed = frozenset(
        at for at, line in enumerate(body) if line.startswith(" ") and before[at] != after[at]
    )
    verdicts = [
        _sql_statements_risk(sides[mark], mark, whole=whole, also_changed=also_changed)[0] for mark in "-+"
    ]
    if True in verdicts:
        return True
    return None if None in verdicts else False


def _patch_over_source(source: str, hunks: Sequence[Hunk]) -> list[str] | None:
    lines = source.split("\n")
    if lines[-1] == "":
        lines.pop()
    body: list[str] = []
    old = new = 0
    for hunk in hunks:
        old_first = hunk.old_start - 1 if hunk.old_count else hunk.old_start
        new_first = hunk.new_start - 1 if hunk.new_count else hunk.new_start
        if not new <= new_first <= len(lines) or old_first - new_first != old - new:
            return None
        body += [" " + line for line in lines[new:new_first]]
        old, new = old_first, new_first
        for line in hunk.body:
            if line.startswith("-"):
                old += 1
            elif line.startswith((" ", "+")) and new < len(lines) and line[1:] == lines[new]:
                old += line.startswith(" ")
                new += 1
            else:
                return None
            body.append(line)
        if (old - old_first, new - new_first) != (hunk.old_count, hunk.new_count):
            return None
    return body + [" " + line for line in lines[new:]]


def _sql_side(body: Sequence[str], mark: str) -> list[str]:
    """#292: one side of a diff body. The other side's lines become empty
    changed lines, so a change that leaves nothing on this side still marks
    the statement it falls in."""
    return [line if line.startswith((" ", mark)) else mark for line in body]


SQL_IDENT_START = "A-Za-z_\x80-\U0010ffff"
SQL_TOKEN = re.compile(
    rf"--|/\*|;|(?<![{SQL_IDENT_START}0-9$])[eE]'|'|\""
    rf"|(?<![{SQL_IDENT_START}0-9$])\$(?:[{SQL_IDENT_START}][{SQL_IDENT_START}0-9]*)?\$"
)
SQL_COMMENT = re.compile(r"/\*|\*/")


class SqlLexState(NamedTuple):
    comment_depth: int
    quote: str | None


def _sql_quote(opener: str) -> tuple[re.Pattern[str], str]:
    """The pattern that scans a quoted run, and the match that closes it."""
    if opener in ("'", '"'):
        return re.compile(re.escape(opener * 2) + "|" + re.escape(opener)), opener
    if opener in ("e'", "E'"):
        return re.compile(r"\\.|''|'", re.DOTALL), "'"
    return re.compile(re.escape(opener)), opener


def _sql_statements_risk(
    lines: Sequence[str], mark: str, *, whole: bool, also_changed: Collection[int] = ()
) -> tuple[bool | None, list[SqlLexState]]:
    """#195: lexes one side of a diff body from line 1 as PostgreSQL. Comments
    are dropped; quoted strings, identifiers and dollar-quoted bodies keep
    their words but never end a statement. #292: a whole file that ends inside
    a comment or quote, or a lone hunk that ends inside a changed statement,
    cannot be classified."""
    text, changed, risky, bare_cr_or_escape_string = "", False, False, False
    depth, quote, close = 0, None, ""
    states: list[SqlLexState] = []
    for index, line in enumerate(lines):
        states.append(SqlLexState(depth, None if quote is None else quote.pattern))
        mine = line.startswith(mark) or index in also_changed
        changed = changed or mine
        bare_cr_or_escape_string = bare_cr_or_escape_string or "\r" in line.removesuffix("\r")
        code, at = line[1:] + "\n", 0
        while at < len(code):
            if depth:
                found = SQL_COMMENT.search(code, at)
                if found is None:
                    break
                at = found.end()
                depth += 1 if found.group() == "/*" else -1
                text += "" if depth else " "
                continue
            if quote is not None:
                found = quote.search(code, at)
                piece = code[at : len(code) if found is None else found.end()]
                text += piece
                changed = changed or (mine and bool(piece.strip()))
                if found is None:
                    break
                at = found.end()
                if found.group() == close:
                    quote = None
                continue
            found = SQL_TOKEN.search(code, at)
            piece = code[at : len(code) if found is None else found.start()]
            text += piece
            changed = changed or (mine and bool(piece.strip()))
            if found is None:
                break
            token, at = found.group(), found.end()
            if token == ";":
                risky = risky or (changed and bool(RISKY_CHANGE.search(text)))
                text, changed = "", False
            elif token == "--":
                text, at = text + " ", len(code)
            elif token == "/*":
                depth = 1
            else:
                bare_cr_or_escape_string = bare_cr_or_escape_string or token in ("e'", "E'")
                quote, close = _sql_quote(token)
                text += token
    if risky or (changed and RISKY_CHANGE.search(text)):
        return True, states
    realtime_possible = not whole or any(RISKY_CHANGE.search(line) for line in lines)
    if bare_cr_or_escape_string and realtime_possible:
        return None, states
    unfinished = bool(depth) or quote is not None
    begun = changed and (unfinished or bool(text.strip()))
    return (None if (unfinished if whole else begun) else False), states
