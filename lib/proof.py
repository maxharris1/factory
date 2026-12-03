"""The proof a builder's ready owes for each acceptance criterion (#1032).

The ticket's builder criteria (lib/feeder.py parse_intake) each need one
entry in the ready's `## Proof` section, keyed by the criterion's id: its
own `ac-<n>:` prefix, else `ac-<position>` among the builder criteria. A
`review` criterion's entry gives the command in a code span and its output
in a fenced block, references an earlier valid `review` entry whose own
command and output block are non-empty, or references a top-level shared
command and fenced-output block at the start of `## Proof` while naming the
assertion or test that covers the criterion. A `qa` criterion's entry gives
the verify skill's command and output and names each journey the criterion
binds (lib/journeys.py qa_tag), or says `unverified` and gives the failed
doctor command and its output instead. A bare `qa` tag binds the ticket's
Features journeys, read from whole lines of the brief's ticket quote, else
from the source issue's full body. When neither shows a Features line, its
journeys are None and only the `unverified` form proves it.

The dispatcher stores what a ticket requires in the job detail under
`proof`; `orch job done` refuses a ready that misses an entry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, NamedTuple, get_args

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib.journeys import qa_tag

Kind = Literal["review", "qa"]

_ID = re.compile(r"^ac-\d+$")
_AC_ID = re.compile(r"\bac-\d+\b", re.IGNORECASE)
_PREFIX = re.compile(r"^(ac-\d+)\s*:\s*", re.IGNORECASE)
_ENTRY_ID = re.compile(r"^\s*(ac-\d+)\b", re.IGNORECASE)
_STATUS_PREFIX = re.compile(
    r"^\s*ac-\d+\b(?:\s*[:\-—–])?(?:\s*(?:\((?:review|qa)\)|(?:review|qa)(?=\s*[:\-—–])))?\s*(?:[:\-—–]\s*)?",
    re.IGNORECASE,
)
_UNVERIFIED_END = r"(?=\s*(?:$|[.,;:!?—–/()\[\]\n\x00]|-(?!\w))|\s+(?:because|since|due\s+to)\b)"
_UNVERIFIED_TAG = re.compile(r"[\(\[]\s*unverified\s*[\)\]]", re.IGNORECASE)
_UNVERIFIED_STATUS = re.compile(r"\bstatus\s*[:=]\s*unverified" + _UNVERIFIED_END, re.IGNORECASE)
_UNVERIFIED_CLAUSE = re.compile(
    r"(?:^|[.;!/—–\n\x00]|\s-\s)\s*"
    r"(?:"
    r"status\s*(?:is|[:=])\s*"
    r"|(?:(?:this\s+)?(?:entry|criterion|proof)|ac-\d+|it|this)\s+is\s+(?:(?:still|currently)\s+)?(?:(?:marked|declared)\s+(?:as\s+)?)?"
    r"|(?:marked|declared|left|remains?|still|currently)\s+(?:as\s+)?"
    r")?"
    r"unverified" + _UNVERIFIED_END,
    re.IGNORECASE,
)
_CUT = re.compile(r"\n\[cut at \d+ characters\]\Z")
_FENCE_CLOSE = re.compile(r"^ *(`{3,}|~{3,})\s*$")
_LEADING_KIND = re.compile(r"^\s*(?:\((?:review|qa)\)|(?:review|qa))\s*:?\s*", re.IGNORECASE)
_WORD_PART = re.compile(r"[a-z0-9]+")
_CAMEL_SPLIT = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_CASE = re.compile(r"[a-z][A-Z]")
_IDENT_SEP = re.compile(r"[_.:/#-]")
_CODE_CUE_PREFIX = re.compile(
    r"\b(?:tests?|assertions?|cases?|specs?|checks?|asserts|verifies|confirms)\s*[:=\-(]?\s*$",
    re.IGNORECASE,
)
_TEST_IDENT = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"test_[A-Za-z0-9_]+"
    r"|[A-Za-z0-9_]+_test"
    r"|Test[A-Z][A-Za-z0-9_]*"
    r"|test[A-Z][A-Za-z0-9_]*"
    r")(?![A-Za-z0-9_])"
)
_BARE_TEST_OR_FILE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"[A-Za-z0-9_./-]+::[A-Za-z0-9_.:-]+"
    r"|(?:[A-Za-z0-9_./-]+/)?[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|rb|java|kt|cs|cpp|c|sh)"
    r"|test_[A-Za-z0-9_]+"
    r"|[A-Za-z0-9_]+_test"
    r"|Test[A-Z][A-Za-z0-9_]*"
    r"|test[A-Z][A-Za-z0-9_]*"
    r")(?![A-Za-z0-9_])"
)
_CLAUSE_BREAK = re.compile(r"[.;,!?\n—–]")
_PROSE_CLAUSE = re.compile(r"[.;!?\n—–]+")
_HEADING = "proof"
_MARKDOWN = MarkdownIt("commonmark")

_REF_BRIDGE = (
    r"(?:the|same|shared|verification|test|pytest|proof|command|output|run|suite|entry|in|from|of|for|with|as)"
)
_CHAINED_IDS = r"(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)(?:entry\s+)?ac-\d+)*"
_ENTRY_REF = re.compile(
    r"\b(?:"
    r"same(?:\s+(?:shared|verification|test|pytest|proof|command|output|run|suite|and|or)(?:/(?:output|command|run))?){0,5}"
    r"\s+as\s+(?:(?:the|entry|proof|run|in|for|of)\s+){0,3}"
    r"|(?:covered|proven|proved|verified|tested|shown|validated)\s+(?:by|in|under|with)\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|see\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|(?:shared|shares|reuses?)\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|included\s+in\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|(?:run|output|command)\s+(?:in|from|of)\s+(?:(?:the|entry|proof)\s+){0,2}"
    r")ac-\d+\b" + _CHAINED_IDS,
    re.IGNORECASE,
)
_SHARED_REF = re.compile(
    r"\b(?:"
    r"shared\s+(?:(?:verification|test|pytest|proof)\s+)?(?:run|block|command|output|verification|execution)(?:\s+above)?"
    r"|(?:(?:same|shared)\s+)?(?:(?:verification|test|pytest|proof)\s+)?(?:run|command|output|block)\s+(?:as\s+)?above"
    r"|(?:same\s+as|(?:covered|proven|proved|verified|tested|shown|validated)\s+(?:by|in|under|with)|see)"
    r"\s+(?:the\s+)?(?:shared\s+)?above"
    r")\b",
    re.IGNORECASE,
)
_SHARED_REF_BRIDGE = re.compile(
    r"(?:\b(?:same(?:\s+as)?|"
    r"(?:covered|proven|proved|verified|tested|shown|validated|included)\s+(?:by|in|under|with)|"
    r"see|reuses?|shares?|shared|from|in|per|via)\s+)?"
    r"(?:\bthe\s+)?$",
    re.IGNORECASE,
)
_REF_NEG_PREFIX = re.compile(
    r"\b(?:"
    r"not|no|never|neither|nor|without|none|cannot|"
    r"(?:can|doesn|don|didn|isn|aren|wasn|weren|won|wouldn|shouldn|couldn|hasn|haven|hadn)['’]t|"
    r"unable\s+to|fails?\s+to|failed\s+to|"
    r"excluded|omitted|missing\s+from|absent\s+from|"
    r"separate|different|unlike|outside|skipped|failed|failing|"
    r"uncovered|untested|unproven|unproved"
    r")\b",
    re.IGNORECASE,
)
_REF_NEG_SUFFIX = re.compile(
    r"^\s*(?:"
    r"(?:[^.,;!\n]*?)\?(?=\s|$)"
    r"|(?:[\(\[,]\s*|[—–-]\s*)(?:(?:not\s+(?:yet\s+)?|(?:does|did|do|can|will|would|could|should)\s+not\s+|(?:doesn|didn|don|can|won|wouldn|couldn|shouldn)['’]t\s+|cannot\s+|never\s+)(?:covered|covers?|verified|verif(?:y|ies)|tested|tests?|proven|proved|proves?|included|includes?|applicable|runs?|ran|in\b)|uncovered|untested|unverified|skipped|failed|failing|omitted|excluded|missing)\b"
    r"|(?:\([^)]*\)\s*)?(?:"
    r"(?:does|did|do|will|would|could|should|can|may|might)\s+not"
    r"|cannot"
    r"|(?:doesn|didn|don|won|wouldn|couldn|shouldn|can|isn|aren|wasn|weren|hasn|haven|hadn)['’]t"
    r"|never"
    r"|(?:is|was|were|are|has|have)\s+(?:not|missing|incomplete|separate|excluded|omitted|skipped|failed|failing|uncovered|untested|unproven|unproved)"
    r"|skips?|skipped|omits?|omitted|excludes?|excluded|fails?|failed|failing"
    r")\b"
    r")",
    re.IGNORECASE,
)
_META_CUE_WORDS = frozenset({
    "asserts", "asserting", "assertion",
    "checks", "checking",
    "verifies", "verifying",
    "tests", "testing", "test",
    "confirms", "confirming",
    "validates", "validating",
    "proves", "proving",
    "ensures", "ensuring",
    "covers", "covering",
    "exercises", "exercising",
    "case", "spec",
})
_BEHAVIORAL_CUE_WORDS = frozenset({
    "rejects", "accepts", "blocks", "allows", "requires", "returns",
    "raises", "throws", "prevents", "enforces", "preserves",
})
_ASSERTION_CUE = re.compile(
    r"\b(?:" + "|".join(sorted(_META_CUE_WORDS | _BEHAVIORAL_CUE_WORDS)) + r")\b",
    re.IGNORECASE,
)
_SHARED_FILLER = _META_CUE_WORDS | frozenset({
    "assert", "assertions", "check", "verify", "confirm", "confirmed", "validate", "validated",
    "prove", "ensure", "cover", "exercise", "cases", "specs", "suite", "suites",
    "covered", "verified", "proven", "proved", "tested", "same", "see", "uses", "using",
    "reuses", "reuse", "shares", "share", "shared", "included", "shown",
    "run", "runs", "block", "command", "output", "above", "below", "top", "level",
    "review", "qa", "proof", "entry", "entries", "section", "criterion", "criteria",
    "verification", "execution",
    "all", "everything", "nothing", "something", "anything", "both", "each", "every",
    "either", "neither", "none", "zero", "whole", "full", "entire", "some", "any",
    "many", "much", "most", "more", "other", "others", "such", "here", "there",
    "also", "too", "still", "just", "only", "very", "well",
    "passed", "passes", "pass", "passing", "failed", "fails", "fail", "failing",
    "failure", "failures", "error", "errors", "regression", "regressions",
    "ok", "okay", "green", "works", "working", "done", "clean", "cleanly",
    "succeeded", "succeeds", "success", "successfully", "result", "results",
    "properly", "correctly", "completely", "fully", "totally", "overall",
    "handled", "satisfied", "met", "issues", "issue", "looks", "good", "fine",
    "great", "nice", "awesome", "lgtm",
    "pytest", "jest", "vitest", "unittest", "mocha", "cargo", "npm", "npx",
    "yarn", "pnpm", "python", "python3", "node", "go", "make", "tox", "nox",
    "rspec", "phpunit",
    "from", "by", "in", "for", "with", "without", "per", "as", "of", "on", "to", "at",
    "into", "out", "up", "over", "under", "about", "through",
    "the", "this", "that", "these", "those", "it", "its", "they", "them", "their", "we", "our",
    "is", "are", "was", "were", "be", "been", "being", "do", "does", "did",
    "has", "have", "had", "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "and", "or", "but", "nor", "not", "no", "if", "when", "while", "where",
    "which", "who", "what", "how", "than", "then", "so", "a", "an",
})


@dataclass(frozen=True)
class Required:
    id: str
    kind: Kind
    journeys: tuple[str, ...] | None = ()


class _CutFence(NamedTuple):
    indent: str
    first_cut_line: int
    closing_line: int


class _CodeSpan(NamedTuple):
    content: str
    preceded_by_cue: bool


@dataclass(frozen=True)
class _Direct:
    pass


@dataclass(frozen=True)
class _EntryRef:
    targets: tuple[str, ...]


@dataclass(frozen=True)
class _SharedRef:
    assertion: str


@dataclass(frozen=True)
class _Incomplete:
    reason: str


_ProofSource = _Direct | _EntryRef | _SharedRef | _Incomplete


@dataclass(frozen=True)
class _SharedBlock:
    codes: int
    outputs: int
    empty_fences: int

    @property
    def valid(self) -> bool:
        return self.codes > 0 and self.outputs > 0 and self.empty_fences == 0


@dataclass(frozen=True)
class _Entry:
    order: int
    codes: int
    outputs: int
    empty_fences: int
    text: list[str]
    unverified: bool
    source: _ProofSource


@dataclass(frozen=True)
class _ProofSection:
    shared: _SharedBlock | None
    entries: dict[str, _Entry]


def required(brief: str, issue_body: str | None = None) -> tuple[Required, ...]:
    """The proof each builder criterion of the brief's ticket needs, in order."""
    from lib.evidence.criteria import quoted_ticket
    from lib.feeder import parse_intake

    ticket = quoted_ticket(brief)
    template = parse_intake(ticket, ())
    every = _journeys(_whole_lines(ticket)) or _journeys(issue_body or "") or None
    items: list[Required] = []
    for position, item in enumerate(_listed_above_quote(brief, ticket) or template.criteria, start=1):
        prefix = _PREFIX.match(item)
        criterion = prefix.group(1).lower() if prefix else f"ac-{position}"
        tag = qa_tag(item[prefix.end():] if prefix else item)
        if tag is None:
            items.append(Required(criterion, "review"))
        else:
            items.append(Required(criterion, "qa", tag.journeys or every))
    return tuple(items)


def _listed_above_quote(brief: str, ticket: str) -> tuple[str, ...]:
    from lib.feeder import parse_intake

    return parse_intake(brief[:brief.find(ticket)], ()).criteria if ticket != brief else ()


def _journeys(ticket: str) -> tuple[str, ...]:
    from lib.feeder import parse_intake

    return tuple(journey.id for journey in parse_intake(ticket, ()).journeys)


def _whole_lines(ticket: str) -> str:
    cut = _CUT.search(ticket)
    return ticket[:cut.start()].rpartition("\n")[0] if cut else ticket


def to_detail(items: tuple[Required, ...]) -> list[dict]:
    return [
        {"id": item.id, "kind": item.kind, "journeys": None if item.journeys is None else list(item.journeys)}
        for item in items
    ]


def from_detail(value: object) -> tuple[Required, ...] | None:
    """The items a job detail's `proof` holds; None when it holds none or is malformed."""
    if not isinstance(value, list):
        return None
    items: list[Required] = []
    for entry in value:
        if not isinstance(entry, dict):
            return None
        criterion, kind, journeys = entry.get("id"), entry.get("kind"), entry.get("journeys")
        if (
            not isinstance(criterion, str)
            or not _ID.fullmatch(criterion)
            or kind not in get_args(Kind)
            or not (journeys is None and kind == "qa" or isinstance(journeys, list))
            or not all(isinstance(journey, str) for journey in journeys or ())
        ):
            return None
        items.append(Required(criterion, kind, None if journeys is None else tuple(journeys)))
    return tuple(items)


def missing(items: tuple[Required, ...], ready_body: str) -> list[str]:
    """Why the ready's Proof section does not prove items; empty when it does."""
    section = _parse_section(ready_body)
    absent = [item.id for item in items if item.id not in section.entries]
    found = [f"ready has no Proof entry for {', '.join(absent)}"] if absent else []
    required_by_id = {item.id: item for item in items}
    for item in items:
        entry = section.entries.get(item.id)
        if entry is not None:
            found.extend(_problems(item, entry, section, required_by_id))
    return found


def _problems(
    item: Required,
    entry: _Entry,
    section: _ProofSection,
    required_by_id: dict[str, Required],
) -> list[str]:
    name = f"Proof entry {item.id} ({item.kind})"
    if item.kind == "review":
        return _review_problems(name, item, entry, section, required_by_id)
    shown = entry.codes > 0 and entry.outputs > 0 and entry.empty_fences == 0
    text = "\n".join(entry.text)
    if entry.unverified:
        return [] if shown else [
            f"{name} is unverified but lacks the doctor command in backticks and its output in a fenced block"
        ]
    if item.journeys is None:
        return [
            f"{name} binds journeys neither the brief's ticket quote nor the source issue shows, so write it as "
            "unverified with the doctor command in backticks and its output in a fenced block"
        ]
    found = [] if shown else [
        f"{name} needs the verify-skill command in backticks and its output in a fenced block"
    ]
    unnamed = [
        journey for journey in item.journeys
        if not re.search(rf"(?<![a-z0-9-]){re.escape(journey)}(?![a-z0-9-])", text)
    ]
    if unnamed:
        found.append(f"{name} does not name journey {', '.join(unnamed)}")
    return found


def _review_problems(
    name: str,
    item: Required,
    entry: _Entry,
    section: _ProofSection,
    required_by_id: dict[str, Required],
) -> list[str]:
    source = entry.source
    if isinstance(source, _Direct):
        return []
    if isinstance(source, _Incomplete):
        return [f"{name} {source.reason}"]
    if isinstance(source, _EntryRef):
        return _entry_ref_problems(name, item, entry, source.targets, section.entries, required_by_id)
    return _shared_ref_problems(name, source.assertion, section.shared)


def _entry_ref_problems(
    name: str,
    item: Required,
    entry: _Entry,
    targets: tuple[str, ...],
    entries: dict[str, _Entry],
    required_by_id: dict[str, Required],
) -> list[str]:
    found: list[str] = []
    for target in targets:
        if target == item.id:
            found.append(f"{name} cannot reference itself ({target})")
        elif target not in entries:
            found.append(f"{name} references missing Proof entry {target}")
        elif _has_cycle(item.id, target, entries):
            found.append(f"{name} has a circular reference through {target}")
        elif entries[target].order >= entry.order:
            found.append(f"{name} cannot forward-reference later Proof entry {target}")
        elif target not in required_by_id or required_by_id[target].kind != "review":
            found.append(f"{name} cannot reference non-review Proof entry {target}")
        elif entries[target].unverified:
            found.append(f"{name} cannot reference unverified Proof entry {target}")
        elif not isinstance(entries[target].source, _Direct):
            found.append(
                f"{name} references {target}, which does not have its own valid command and non-empty fenced output block"
            )
    return found


def _shared_ref_problems(name: str, assertion: str, shared: _SharedBlock | None) -> list[str]:
    found: list[str] = []
    if shared is None:
        found.append(f"{name} references a shared verification run, but ## Proof has no top-level shared block")
    elif shared.empty_fences > 0:
        found.append(f"{name} references a shared verification run whose fenced output block is empty")
    elif not shared.valid:
        found.append(
            f"{name} references a shared verification run, but the top-level block needs the command in backticks "
            "and its output in a fenced block"
        )
    if not assertion:
        found.append(
            f"{name} references a shared verification run but does not name the assertion or test covering it"
        )
    return found


def _has_cycle(start: str, target: str, entries: dict[str, _Entry]) -> bool:
    def walk(node: str, path: frozenset[str]) -> bool:
        if node in path:
            return True
        entry = entries.get(node)
        if entry is None or not isinstance(entry.source, _EntryRef):
            return False
        next_path = path | {node}
        return any(walk(nxt, next_path) for nxt in entry.source.targets)

    return walk(target, frozenset({start}))


def _parse_section(body: str) -> _ProofSection:
    tokens = _parse_with_raw_output(body or "")
    section = _section(tokens)
    entries: dict[str, _Entry] = {}
    first_entry_start = section.stop
    for start, end in _top_level_items(tokens, section):
        first = tokens[start + 2] if tokens[start + 1].type == "paragraph_open" else None
        match = _ENTRY_ID.match(_inline_text(first)) if first is not None else None
        if match is None:
            continue
        if first_entry_start == section.stop:
            first_entry_start = start
        entry_id = match.group(1).lower()
        if entry_id in entries:
            continue
        id_span = _leading_code(first)
        codes = 0
        outputs = 0
        empty_fences = 0
        text: list[str] = []
        status_parts: list[str] = []
        non_id_codes: list[_CodeSpan] = []
        post_prefix_parts: list[str] = []
        for token in tokens[start:end]:
            if token.type == "inline":
                entry_id_span = id_span if token is first else None
                prev_text = ""
                for child in token.children or ():
                    if _is_command_span(child, entry_id_span):
                        codes += 1
                        non_id_codes.append(_CodeSpan(child.content, bool(_CODE_CUE_PREFIX.search(prev_text))))
                        prev_text = ""
                    elif child.type == "text":
                        prev_text += child.content
                    elif child.type in ("softbreak", "hardbreak", "code_inline"):
                        prev_text = ""
                inline_str = _inline_text(token)
                text.append(inline_str)
                status_parts.append(_status_text(token, entry_id_span))
                post_prefix_parts.append(inline_str[match.end():] if token is first else inline_str)
            elif token.type in ("fence", "code_block"):
                if token.content.strip():
                    outputs += 1
                else:
                    empty_fences += 1
                text.append(token.content)
        post_prefix = "\n".join(post_prefix_parts)
        source = _classify_entry(codes, outputs, empty_fences, post_prefix, non_id_codes)
        entries[entry_id] = _Entry(
            order=len(entries),
            codes=codes,
            outputs=outputs,
            empty_fences=empty_fences,
            text=text,
            unverified=_is_unverified_status("\n".join(status_parts)),
            source=source,
        )
    shared = _shared_block(tokens, section.start, first_entry_start)
    return _ProofSection(shared=shared, entries=entries)


def _shared_block(tokens: list[Token], start: int, stop: int) -> _SharedBlock | None:
    codes = 0
    outputs = 0
    empty_fences = 0
    for index in range(start, stop):
        token = tokens[index]
        if token.type == "inline" and token.level == 1 and index > start and tokens[index - 1].type == "paragraph_open":
            codes += sum(_is_command_span(child) for child in token.children or ())
        elif token.type in ("fence", "code_block") and token.level == 0:
            if token.content.strip():
                outputs += 1
            else:
                empty_fences += 1
    return _SharedBlock(codes, outputs, empty_fences) if (codes or outputs or empty_fences) else None


def _is_command_span(child: Token, id_span: Token | None = None) -> bool:
    if child.type != "code_inline" or child is id_span:
        return False
    content = child.content.strip()
    lower = content.lower()
    return bool(content) and lower != "unverified" and _ID.fullmatch(lower) is None


def _status_text(token: Token, id_span: Token | None) -> str:
    parts: list[str] = []
    for child in token.children or ():
        if child.type == "text":
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif child is id_span:
            parts.append(child.content)
        elif child.type == "code_inline":
            parts.append("unverified" if child.content.strip().lower() == "unverified" else "\x00")
    return "".join(parts)


def _is_unverified_status(status_text: str) -> bool:
    body = _STATUS_PREFIX.sub("", status_text, count=1)
    return bool(
        _UNVERIFIED_TAG.search(body)
        or _UNVERIFIED_STATUS.search(body)
        or _UNVERIFIED_CLAUSE.search(body)
    )


def _is_affirmative_ref(text: str, match: re.Match[str]) -> bool:
    prefix = text[:match.start()]
    last_break = None
    for brk in _CLAUSE_BREAK.finditer(prefix):
        last_break = brk
    clause_prefix = prefix[last_break.end():] if last_break is not None else prefix
    if _REF_NEG_PREFIX.search(clause_prefix):
        return False
    return _REF_NEG_SUFFIX.search(text[match.end():]) is None


def _classify_entry(
    codes: int,
    outputs: int,
    empty_fences: int,
    post_prefix: str,
    non_id_codes: list[_CodeSpan],
) -> _ProofSource:
    if empty_fences > 0:
        return _Incomplete("has an empty fenced output block")
    if codes > 0 and outputs > 0:
        return _Direct()
    body = _LEADING_KIND.sub("", post_prefix)
    targets = tuple(dict.fromkeys(
        target.lower()
        for ref in _ENTRY_REF.finditer(body)
        if _is_affirmative_ref(body, ref)
        for target in _AC_ID.findall(ref.group(0))
    ))
    if targets:
        return _EntryRef(targets)
    shared_refs = [ref for ref in _SHARED_REF.finditer(body) if _is_affirmative_ref(body, ref)]
    if shared_refs:
        return _SharedRef(_extract_shared_assertion(body, shared_refs, non_id_codes))
    return _Incomplete("needs the command in backticks and its output in a fenced block")


def _extract_shared_assertion(
    body: str,
    shared_refs: list[re.Match[str]],
    non_id_codes: list[_CodeSpan],
) -> str:
    for span in non_id_codes:
        found = _code_span_assertion(span.content, span.preceded_by_cue)
        if found:
            return found
    prose = _AC_ID.sub(" ", _strip_shared_refs(body, shared_refs))
    bare = _BARE_TEST_OR_FILE.search(prose)
    if bare is not None:
        return bare.group(0)
    for clause in _PROSE_CLAUSE.split(prose):
        if not _ASSERTION_CUE.search(clause):
            continue
        words = list(dict.fromkeys(_substantive_words(clause)))
        if len(words) >= 2:
            return " ".join(words)
    return ""


def _code_span_assertion(code: str, preceded_by_cue: bool) -> str:
    stripped = code.strip()
    if not stripped or _ID.fullmatch(stripped.lower()) or stripped.lower() == "unverified":
        return ""
    if _TEST_IDENT.search(stripped):
        return stripped
    words = _substantive_words(stripped)
    if (
        not any(char.isspace() for char in stripped)
        and not stripped.startswith("-")
        and (_IDENT_SEP.search(stripped) or _CAMEL_CASE.search(stripped))
        and words
    ):
        return stripped
    if len(set(words)) >= 2:
        return stripped
    if preceded_by_cue and words:
        return stripped
    return ""


def _strip_shared_refs(body: str, refs: list[re.Match[str]]) -> str:
    parts: list[str] = []
    cursor = 0
    for ref in refs:
        parts.append(_SHARED_REF_BRIDGE.sub("", body[cursor:ref.start()]))
        parts.append(" ")
        cursor = ref.end()
    parts.append(body[cursor:])
    return "".join(parts)


def _substantive_words(text: str) -> list[str]:
    split = _CAMEL_SPLIT.sub(r"\1 \2", text).lower()
    return [
        word for word in _WORD_PART.findall(split)
        if len(word) >= 2 and any(char.isalpha() for char in word) and word not in _SHARED_FILLER
    ]


def _parse_with_raw_output(body: str) -> list[Token]:
    """CommonMark ends a list item at a fence line indented less than the item, dropping raw pasted output."""
    lines = body.splitlines(keepends=True)
    while True:
        tokens = _MARKDOWN.parse("".join(lines))
        cut = _cut_fence(tokens, _section(tokens), lines)
        if cut is None:
            return tokens
        short = [
            index for index in range(cut.first_cut_line, cut.closing_line + 1)
            if lines[index].strip() and len(lines[index]) - len(lines[index].lstrip(" ")) < len(cut.indent)
        ]
        if not short:
            return tokens
        for index in short:
            lines[index] = cut.indent + lines[index]


def _cut_fence(tokens: list[Token], section: range, lines: list[str]) -> _CutFence | None:
    for index in section:
        token = tokens[index]
        if token.type != "fence" or not _in_list_item(tokens, index):
            continue
        opener, last = token.map[0], token.map[1] - 1
        if last > opener and _closes(lines[last], token.markup):
            continue
        close = next((line for line in range(token.map[1], len(lines)) if _closes(lines[line], token.markup)), None)
        if close is None:
            continue
        return _CutFence(" " * lines[opener].index(token.markup), token.map[1], close)
    return None


def _in_list_item(tokens: list[Token], index: int) -> bool:
    depth = 0
    for token in reversed(tokens[:index]):
        depth += token.nesting
        if depth > 0:
            return token.type == "list_item_open"
    return False


def _closes(line: str, markup: str) -> bool:
    closer = _FENCE_CLOSE.match(line)
    return closer is not None and closer.group(1)[0] == markup[0] and len(closer.group(1)) >= len(markup)


def _section(tokens: list[Token]) -> range:
    level = None
    begin = len(tokens)
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.level != 0:
            continue
        depth = int(token.tag[1])
        if level is not None and depth <= level:
            return range(begin, index)
        if level is None and tokens[index + 1].content.strip().lower() == _HEADING:
            level, begin = depth, index + 3
    return range(begin, len(tokens))


def _top_level_items(tokens: list[Token], section: range) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = None
    for index in section:
        token = tokens[index]
        if token.level != 1:
            continue
        if token.type == "list_item_open":
            start = index
        elif token.type == "list_item_close" and start is not None:
            spans.append((start, index))
            start = None
    return spans


def _leading_code(token: Token) -> Token | None:
    first = next((child for child in token.children or () if child.content.strip()), None)
    return first if first is not None and first.type == "code_inline" else None


def _inline_text(
    token: Token, kinds: tuple[str, ...] = ("text", "code_inline", "softbreak", "hardbreak")
) -> str:
    return "".join(
        "\n" if child.type in ("softbreak", "hardbreak") else child.content
        for child in token.children or ()
        if child.type in kinds
    )
