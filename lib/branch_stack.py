from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib.feeder_gates import Wait, github_ref, limit_references

ABANDONED_STACK_WAKE = "feeder-stack-abandoned:"
_MARKDOWN = limit_references(MarkdownIt("commonmark").enable("strikethrough"))
_REF = r"(?:(?:PR|pull request|issue)s?\s+)?#[1-9]\d{0,17}\b(?!['’]s\b|-\w)"
_NOUN = r"(?:ticket|issue|PR|pull request|task|part|change|work)"
_REPLACES = re.compile(
    rf"\(?(?:(?:this(?:\s+{_NOUN})?|{_NOUN}(?=\s+#)|(?=#))\s*(?:\(?#(?P<own>\d+)\)?)?\s+(?:(?:now|also)\s+)?)?"
    r"replaces:?\s+",
    re.IGNORECASE,
)
_REFS = re.compile(rf"{_REF}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){_REF})*", re.IGNORECASE)
_BRACKET_ASIDE = re.compile(r"(?<=\d)\s*(?:\((?:[^()]|\([^()]*\))*\)|\[[^\[\]]*\])")
_TYPED_DASH = re.compile(r"\s-\s|-{2,3}")
_DASH_ASIDE = re.compile(r"(?<=\d)\s*([—–]).*?\1")
_ASIDE_WORD = r"whose|which|because|both|all|each|an?|the"
_COMMA_ASIDE = re.compile(
    rf"(?<=\d)(?:,\s+(?:{_ASIDE_WORD}|with|since|as|now)\b[^,#]*)+(?=,\s*(?:and\s+)?{_REF})", re.IGNORECASE
)
# What may follow a list of refs. Otherwise its last refs may be the subject of a new clause.
_LIST_END = re.compile(
    r"\s*(?:$|[.!?;:)]|[—–][^—–]*$|\s+(?:because|but)\b"
    rf"|(?:,\s+(?:{_ASIDE_WORD}|but|with|since|as|now\s+\w+ed)\b[^,]*)*(?:$|,\s+and\b[^,]*$))",
    re.IGNORECASE,
)
# The same after `, and #n`, where #n reads as a subject: leave out every word that could also open its predicate.
_LIST_END_AFTER_NEW_CLAUSE = re.compile(
    rf"\s*(?:$|[.!?;:)]|[—–][^,—–]*$|(?:\s+because\b[^,—–]*)?(?:,\s+(?:{_ASIDE_WORD}|but)\b[^,—–]*)*$)",
    re.IGNORECASE,
)
_NEW_CLAUSE = re.compile(r",\s*and\s", re.IGNORECASE)
_SPLIT_FROM = re.compile(r"Split from #([1-9]\d{0,17})\b")
_NUMBER = re.compile(r"#(\d+)")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[(A-Z])|(?<=;)\s+(?=[Tt]his\b)|\n")
_FIELD = re.compile(r"[A-Z][A-Za-z ]*:\s+\S")
_STATEMENT = re.compile(r"This\b|(?!Replaces\b)[A-Z][A-Za-z ]*:\s")
_TOP_LIST_ITEM_LEVEL = 3


class IssueStatus(Protocol):
    @property
    def state(self) -> str: ...

    @property
    def reason(self) -> str | None: ...


@dataclass(frozen=True)
class Blocker:
    pr: int
    source_issues: tuple[int, ...] = ()
    abandoned: bool = False


def classify_blocker(
    pr: int,
    rows: Sequence[tuple[str, str]],
    read_issue: Callable[[int], IssueStatus],
    on_error: Callable[[int, Exception], None] | None = None,
) -> Blocker:
    numbers = set()
    for tracker, key in rows:
        if tracker != "github" or not key.isascii() or not key.isdecimal():
            return Blocker(pr)
        number = int(key)
        if not number:
            return Blocker(pr)
        numbers.add(number)
    issues = tuple(sorted(numbers))
    abandoned = bool(issues)
    for number in issues:
        try:
            issue = read_issue(number)
            if issue.state != "closed" or issue.reason != "not_planned":
                abandoned = False
        except Exception as exc:
            if on_error is not None:
                on_error(number, exc)
            abandoned = False
    return Blocker(pr, issues, abandoned)


def _prose_with_nul_for_other_spans(tokens: Iterable[Token]) -> str:
    text = []
    cut = 0
    for token in tokens:
        if token.type in ("s_open", "s_close", "link_open", "link_close"):
            cut += token.nesting
            text.append("\0")
        elif token.type in ("softbreak", "hardbreak"):
            text.append("\n")
        elif token.type == "text" and not cut:
            text.append(token.content)
        elif not token.nesting:
            text.append("\0")
    return "".join(text)


def _visible_paragraphs(body: str) -> Iterator[str]:
    """Each paragraph outside code, quotes, HTML blocks and nested lists, whose parent item may be their subject."""
    quoted = 0
    for token in _MARKDOWN.parse(body):
        if token.type in ("blockquote_open", "blockquote_close"):
            quoted += token.nesting
        elif token.type == "inline" and not quoted and token.level <= _TOP_LIST_ITEM_LEVEL:
            yield _prose_with_nul_for_other_spans(token.children or ())


def _sentences(paragraph: str) -> list[str]:
    """Split at sentence ends and around `Field: value` lines; any other line break continues the sentence."""
    lines = paragraph.split("\n")
    text = lines[0]
    for before, line in zip(lines, lines[1:]):
        starts = _STATEMENT.match(line) or (_FIELD.match(before) and line[:1].isupper())
        text += ("\n" if starts else " ") + line
    return _SENTENCE_BREAK.split(text)


def _listed_refs(text: str) -> list[int]:
    """The refs in the list that starts the text, without any that may be the subject of a clause after it."""
    text = _TYPED_DASH.sub(" — ", " ".join(text.split()))
    text = _COMMA_ASIDE.sub("", _DASH_ASIDE.sub(" ", text))
    match = _REFS.match(text)
    if match is None:
        return []
    refs = [int(number) for number in _NUMBER.findall(match[0])]
    new_clause = _NEW_CLAUSE.search(match[0])
    if (_LIST_END_AFTER_NEW_CLAUSE if new_clause else _LIST_END).match(text, match.end()):
        return refs
    return refs[:match[0].count("#", 0, new_clause.start()) if new_clause else 1]


def replaces_refs(body: str, ticket: int | None = None) -> tuple[int, ...]:
    """What the body says the ticket itself replaces. A sentence with any other subject does not count."""
    found: list[int] = []
    for paragraph in _visible_paragraphs(body):
        for sentence in _sentences(_BRACKET_ASIDE.sub("", paragraph)):
            match = _REPLACES.match(sentence)
            if match is None or (match["own"] and int(match["own"]) != ticket):
                continue
            found += _listed_refs(sentence[match.end():])
    return tuple(dict.fromkeys(found))


def _split_parent(body: str) -> int | None:
    matches = map(_SPLIT_FROM.match, _visible_paragraphs(body))
    return next((int(match[1]) for match in matches if match), None)


def predecessors(
    ticket: int,
    read_body: Callable[[int], str | None],
    split_parent_of: Callable[[int], int | None],
    pr_sources: Callable[[int], Collection[int]],
    on_error: Callable[[int, Exception], None],
    *,
    max_depth: int = 16,
) -> frozenset[int]:
    """The issues and PRs the ticket replaces, directly or through a chain of up to max_depth steps.

    A split part inherits what its parent replaces; the parent itself is not replaced.
    """
    found: set[int] = set()
    seen = {ticket}
    level = [ticket]
    for _ in range(max_depth):
        reached: list[int] = []
        for number in level:
            try:
                body = read_body(number) or ""
            except Exception as exc:
                on_error(number, exc)
                body = ""
            for ref in replaces_refs(body, number):
                sources = pr_sources(ref)
                found.update((ref, *sources))
                reached += sources or (ref,)
            parent = split_parent_of(number) or _split_parent(body)
            if parent is not None:
                reached.append(parent)
        level = [number for number in dict.fromkeys(reached) if number not in seen]
        seen.update(level)
    return frozenset(found - {ticket})


def is_recoverable(blockers: Sequence[Blocker], lineage: Collection[int]) -> bool:
    return bool(blockers) and all(
        blocker.abandoned and not {blocker.pr, *blocker.source_issues}.isdisjoint(lineage)
        for blocker in blockers
    )


def abandoned_stack_detail(
    held: str, wait: Wait, blockers: Sequence[Blocker], outcome: Literal["decision", "queued"] = "decision",
) -> str:
    abandoned = []
    active = []
    for blocker in blockers:
        if blocker.abandoned:
            issues = ", ".join(f"#{number}" for number in blocker.source_issues)
            label = "issue" if len(blocker.source_issues) == 1 else "issues"
            abandoned.append(f"#{blocker.pr} ({label} {issues})")
        else:
            active.append(f"#{blocker.pr}")
    pulls = "PR" if len(abandoned) == 1 else "PRs"
    message = (
        f"{held}. The branch is {wait.reason}. {pulls} {', '.join(abandoned)} will not merge"
        " because each source issue closed as not_planned."
    )
    if active:
        message += f" Still blocked by {', '.join(active)}."
    return message + (" Recovery was queued." if outcome == "queued" else " A decision is needed.")


@dataclass(frozen=True)
class OpenPull:
    commits: frozenset[str]
    complete: bool
    base: str
    head: str
    branch: str


class BranchReads(Protocol):
    def ahead_commits(self, repo: str, base: str, tip: str) -> Sequence[str]: ...

    def open_pull_commits(self, repo: str) -> Mapping[int, OpenPull]: ...

    def pull_commits(self, repo: str, base: str, head: str) -> Collection[str]: ...


def stacked_pulls(
    reads: BranchReads, repo: str, base: str, tip: str, own: int | None
) -> tuple[int, ...]:
    ahead = set(reads.ahead_commits(repo, base, tip))
    if not ahead:
        return ()
    return tuple(sorted(
        number for number, pull in reads.open_pull_commits(repo).items()
        if number != own and _carries(reads, repo, ahead, pull)
    ))


def _carries(reads: BranchReads, repo: str, ahead: set[str], pull: OpenPull) -> bool:
    if not ahead.isdisjoint(pull.commits):
        return True
    if pull.complete:
        return False
    return not ahead.isdisjoint(reads.pull_commits(repo, pull.base, pull.head))


def stack_wait(repo: str, where: str, pulls: Sequence[int]) -> Wait:
    labels = ", ".join(github_ref(repo, number).label(repo) for number in pulls)
    whose = "its" if len(pulls) == 1 else "their"
    return Wait(f"waiting on {labels} ({where} carries {whose} commits)")
