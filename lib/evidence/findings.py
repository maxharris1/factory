"""Earlier blocking findings and the reviewed head, for the evidence bundle (#164).

A pure function: the caller reads the PR's comments and the base it recorded
for each review round, and passes them in. Round 1 has nothing to carry.

Only the reviewers' earlier verdicts count: a `kind=verdict` comment with
`role=reviewer`, `from=` one of the reviewers and a `round` before the current
one, whose author trusted_logins lets speak for that reviewer. When one round
has more than one verdict, the last one counts, as a corrected repost replaces
a rejected one. The caller passes only verdicts the dispatcher accepted.

Each verdict is read in round order as CommonMark. A list item whose leading
paragraph opens with `[blocking] f-<n>` raises or repeats that finding; one
that opens with `[closed] f-<n>` closes it. Markup around the id, as in
`**f-2: ...**`, is allowed. `[minor]` items and `ac-<n>` blockers are not
findings, and nothing inside a code block is read. The finding's text is that
paragraph after the tag, and its rule is what follows `Rule:` in it, up to the
end of that sentence. An APPROVE closes every finding open before it. A
finding raised again keeps its id and takes the later round's text and rule.

The open findings come out ordered by number. The reviewed head is the last
counted verdict's head, and the reviewed base is the base recorded for that
verdict's round, else None.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from markdown_it import MarkdownIt

from lib.dispatcher import Comment, _comment_order, trusted_bots
from lib.handoff import HandoffError, parse_comment
from lib.markdown_items import entries

_ID_END = r"[*_`]*+(?![^\W_]|-[-*_`]*[^\W_])"
_TAGGED = re.compile(rf"^\[(blocking|closed)\]\s+([*_`]*f-([1-9][0-9]*)(?={_ID_END}).*)$", re.IGNORECASE)
_BRIEF_OWNER = re.compile(
    r"[*_`]*(?:[.:][*_`]*)?\s+(?:\|\s+)?"
    r"(?P<detail>[*_`]*Owner[*_`]*:[*_`]*\s+[*_`]*brief[*_`]*(?:\.[*_`]*(?:\s|$)|\s+\||$).*)",
    re.IGNORECASE,
)
_RULE = re.compile(r"\brule:\s*(.+?)(?:\.(?:\s|$)|$)", re.IGNORECASE)
_ROUND = re.compile(r"^([1-9][0-9]*)")
_MARKDOWN = MarkdownIt("commonmark").enable("table")
_CRITERION = re.compile(
    rf"^(?P<tag>\[blocking\]\s+)?[*_`]*ac-(?P<n>[1-9][0-9]*){_ID_END}\s*"
    r"(?:[:,|\u2013\u2014-][*_`]*\s*)?[*_`]*(?P<status>(?:unmet|unverified|unsatisfiable)(?=_*\b))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Finding:
    id: str
    rule: str | None
    text: str
    round: int
    url: str | None


@dataclass(frozen=True)
class FindingsEvidence:
    findings: tuple[Finding, ...]
    reviewed_head: str | None
    reviewed_base: str | None
    verdict_url: str | None


def findings_evidence(
    *,
    comments: Sequence[Comment],
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    reviewers: Collection[str],
    current_round: int,
    bases: Mapping[int, str],
) -> FindingsEvidence:
    """The open earlier findings and the last reviewed head. See the module doc."""
    verdicts = _verdicts(comments, trusted_logins, reviewers, current_round)
    open_findings: dict[int, Finding] = {}
    for (number, is_evidence), (fields, body, comment) in sorted(verdicts.items()):
        if fields.get("verdict") == "APPROVE" or is_evidence:
            open_findings.clear()
        for tag, n, text in _tagged_items(body):
            if tag == "closed":
                open_findings.pop(n, None)
                continue
            rule = _RULE.search(text)
            open_findings[n] = Finding(
                id=f"f-{n}",
                rule=rule.group(1).strip() if rule else None,
                text=text,
                round=number,
                url=comment.url,
            )
    if not verdicts:
        return FindingsEvidence((), None, None, None)
    last_key = max(verdicts)
    last_round = last_key[0]
    fields, _, comment = verdicts[last_key]
    return FindingsEvidence(
        findings=tuple(open_findings[n] for n in sorted(open_findings)),
        reviewed_head=fields.get("head"),
        reviewed_base=bases.get(last_round),
        verdict_url=comment.url,
    )


def _verdicts(
    comments: Sequence[Comment],
    trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
    reviewers: Collection[str],
    current: int,
) -> dict[tuple[int, bool], tuple[dict[str, str], str, Comment]]:
    found: dict[tuple[int, bool], tuple[dict[str, str], str, Comment]] = {}
    for comment in sorted(comments, key=_comment_order):
        try:
            handoff = parse_comment(comment.body)
        except HandoffError:
            continue
        fields = handoff.as_dict()
        number = _ROUND.match(fields.get("round", ""))
        if (
            fields["kind"] == "verdict"
            and fields.get("role") == "reviewer"
            and fields.get("from") in reviewers
            and fields["from"] in trusted_bots(trusted_logins, comment.author)
            and number is not None
            and int(number.group(1)) < current
        ):
            found[(int(number.group(1)), fields.get("check") == "qa-evidence")] = (
                fields,
                handoff.body,
                comment,
            )
    return found


def blocking_ids(body: str) -> frozenset[str]:
    found: set[str] = set()
    for entry in entries(body):
        finding = _TAGGED.match(entry)
        if finding is not None and finding.group(1).lower() == "blocking":
            found.add(f"f-{finding.group(3)}")
        criterion = _CRITERION.match(entry)
        if criterion is not None and (criterion["tag"] or criterion["status"]):
            found.add(f"ac-{criterion['n']}")
    return frozenset(found)


def brief_owned_findings(body: str, *, require_all_blockers: bool = False) -> dict[str, str]:
    owned: dict[str, str] = {}
    other: set[str] = set()
    for entry in entries(body):
        if not entry.lower().startswith("[blocking]"):
            continue
        finding = _TAGGED.match(entry)
        owner = _BRIEF_OWNER.match(entry, finding.end(3)) if finding else None
        if require_all_blockers and owner is None:
            return {}
        if finding is None:
            continue
        key = f"f-{finding.group(3)}"
        if owner is None:
            other.add(key)
        else:
            owned[key] = owner["detail"]
    return {key: text for key, text in owned.items() if key not in other}


def brief_owned_ids(body: str) -> frozenset[str]:
    return frozenset(brief_owned_findings(body))


def _tagged_items(body: str) -> list[tuple[str, int, str]]:
    """Each `[blocking]` or `[closed]` finding item as (tag, number, text)."""
    tokens = _MARKDOWN.parse(body)
    items = []
    for index, token in enumerate(tokens[:-2]):
        if token.type != "list_item_open" or tokens[index + 1].type != "paragraph_open":
            continue
        paragraph = " ".join(tokens[index + 2].content.split())
        match = _TAGGED.match(paragraph)
        if match is not None:
            items.append((match.group(1).lower(), int(match.group(3)), match.group(2)))
    return items
