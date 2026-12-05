from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import takewhile

from lib.approver_commands import parse_slash_go
from lib.dispatch.types import TrackedTicket
from lib.handoff import Handoff, HandoffError, parse_comment

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_MAX_WORDS = "**Max's words**"
_DEFAULT_WORDS = "**Default wording**"
_DEFAULT_HEADER = re.compile(re.escape(_DEFAULT_WORDS) + r" \(Max \d{4}-\d{2}-\d{2} \d{1,2}:\d{2} [AP]M ET\)")
_OPTION = "**Option**"
_STOP = "**Stop**"
_SECTIONS = (_STOP, "**Ticket**")


@dataclass(frozen=True)
class Decision:
    question: str
    options: tuple[str, ...]
    choice: str
    answerer: str
    answered_at: float
    url: str | None
    answer_id: str
    position: int


def record_decisions(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    question_id: str | None,
    decisions: Iterable[Decision],
) -> None:
    connection.executemany(
        """
        INSERT OR IGNORE INTO decisions (
            repo, ticket_id, answer_id, position, question_id, question,
            options, choice, answerer, answered_at, url
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                ticket.repo.lower(),
                ticket.ticket_id,
                decision.answer_id,
                decision.position,
                question_id,
                decision.question,
                json.dumps(list(decision.options)),
                decision.choice,
                decision.answerer,
                decision.answered_at,
                decision.url,
            )
            for decision in decisions
        ],
    )


def _carries_default(handoff: Handoff) -> bool:
    fields = handoff.as_dict()
    return fields["kind"] != "answers" or "state" in fields


def answer_text(body: str) -> str:
    try:
        handoff = parse_comment(body)
    except HandoffError:
        slash = parse_slash_go(body)
        return unquoted(body if slash is None else slash.instruction or "/go", defaults=False)
    return unquoted(handoff.body, defaults=_carries_default(handoff))


def answer_blocks(body: str) -> list[tuple[str, str]]:
    blocks: list[tuple[list[str], list[str] | None]] = []
    fence: str | None = None
    for line in body.splitlines():
        marker = _FENCE.match(line)
        if fence is None and line == "**Question**":
            blocks.append(([], None))
            continue
        if fence is None and line == "**Answer**" and blocks and blocks[-1][1] is None:
            blocks[-1] = (blocks[-1][0], [])
            continue
        if marker is not None:
            if fence is None:
                fence = marker.group(1)[0] * len(marker.group(1))
            elif marker.group(1).startswith(fence) and line.strip() == marker.group(1):
                fence = None
        if blocks:
            question, choice = blocks[-1]
            (question if choice is None else choice).append(line)
    return [
        ("\n".join(question).strip(), "\n".join(choice).strip())
        for question, choice in blocks
        if choice is not None
    ]


def _words_label(line: str, defaults: bool) -> bool:
    return line.startswith(_MAX_WORDS) or (defaults and _DEFAULT_HEADER.fullmatch(line.rstrip()) is not None)


def unquoted(body: str, *, defaults: bool) -> str:
    first, _, rest = body.strip().partition("\n")
    if not _words_label(first, defaults):
        return body.strip()
    return "\n".join(line.removeprefix(">").removeprefix(" ") for line in rest.splitlines()).strip()


def _words_start(lines: list[str], defaults: bool) -> int | None:
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
        elif line in _SECTIONS:
            index += 2
        else:
            return index if _words_label(lines[index], defaults) else None
    return None


def _max_words_block(rest: str, defaults: bool) -> str:
    lines = rest.splitlines()
    start = _words_start(lines, defaults)
    if start is None:
        return rest
    quoted = takewhile(lambda entry: entry.startswith(">"), lines[start + 1 :])
    return "\n".join(entry.removeprefix(">").removeprefix(" ") for entry in quoted).strip()


def explicit_choice(body: str) -> tuple[str, str] | None:
    try:
        handoff = parse_comment(body)
    except HandoffError:
        return None
    lines = handoff.body.strip().splitlines()
    if len(lines) < 2 or lines[0].strip() != _OPTION or not lines[1].strip():
        return None
    option = lines[1].strip()
    rest = "\n".join(lines[2:]).strip()
    return option, _max_words_block(rest, _carries_default(handoff))


def chosen_stop(body: str) -> str | None:
    try:
        handoff = parse_comment(body)
    except HandoffError:
        return None
    lines = handoff.body.strip().splitlines()
    start = _words_start(lines[2:], _carries_default(handoff))
    end = len(lines) - 1 if start is None else 2 + start
    for index, line in enumerate(lines[2:end], start=2):
        if line.strip() == _STOP:
            return lines[index + 1].strip().rpartition("#issuecomment-")[2] or None
    return None


def chosen_words(body: str) -> str:
    text = answer_text(body)
    blocks = answer_blocks(text)
    return "\n\n".join(choice for _, choice in blocks) if blocks else text
