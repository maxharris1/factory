from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from io import StringIO

from lib.journeys import qa_tag
from lib.markdown_fences import FENCE_OPEN
from lib.markdown_items import MARKDOWN
from lib.pricing import tokens_known

_SECTIONS = {
    "ticket": "ticket",
    "plan": "plan",
    "first plan": "plan",
    "rules": "rules",
    "review rules (docs/spec.md section 8)": "rules",
    "skills": "skill_references",
    "skill references": "skill_references",
    "qa evidence": "qa_evidence",
    "evidence": "qa_evidence",
}
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_CRITERION = re.compile(r"^ac-\d+(?: \[[^]]+\])?:\s*", re.IGNORECASE)


@dataclass(frozen=True)
class ByteCounts:
    total_bytes: int
    unique_bytes: int
    redundant_bytes: int
    repeat_method: str = "exact-line-or-criterion-text"


@dataclass(frozen=True)
class ProviderUsage:
    tokens_in: int | None
    tokens_cached: int | None
    tokens_out: int | None


@dataclass(frozen=True)
class PromptCost:
    role: str
    rendered: ByteCounts
    sections: dict[str, ByteCounts]
    provider: ProviderUsage | None
    estimated_tokens: int
    estimate_method: str = "ceil(utf8_bytes/4)"


def _provider(usage: Mapping[str, int | None] | None) -> ProviderUsage | None:
    if not usage:
        return None
    counts = ProviderUsage(usage.get("tokens_in"), usage.get("tokens_cached"), usage.get("tokens_out"))
    if counts.tokens_in is None and counts.tokens_cached is None and counts.tokens_out is None:
        return None
    if not tokens_known(
        usage.get("tokens_unknown"),
        tokens_in=counts.tokens_in or 0,
        tokens_cached=counts.tokens_cached or 0,
        tokens_out=counts.tokens_out or 0,
    ):
        return None
    return counts


def _repeat_unit(line: str) -> str:
    text = line.strip()
    if not text or text.startswith("#") or FENCE_OPEN.match(text):
        return ""
    item = _BULLET.sub("", text)
    if tag := qa_tag(item):
        return tag.text
    if prefix := _CRITERION.match(item):
        return item[prefix.end():]
    return line.rstrip("\r\n")


def _counts(total: int, redundant: int) -> ByteCounts:
    return ByteCounts(total, total - redundant, redundant)


def _section_lines(brief: str) -> Iterator[tuple[str, str]]:
    tokens = MARKDOWN.parse(brief)
    headings = {
        token.map[0]: tokens[i + 1].content.strip().casefold()
        for i, token in enumerate(tokens)
        if token.type == "heading_open" and token.level == 0 and token.tag == "h2" and token.map
    }
    title = ""
    for i, line in enumerate(StringIO(brief, newline="")):
        title = headings.get(i, title)
        if title == "method" and re.match(r"\d+\. QA report `", line):
            yield "qa_evidence", line
        else:
            yield _SECTIONS.get(title, "other"), line


def measure_prompt(
    role: str, brief: str, *, usage: Mapping[str, int | None] | None = None,
) -> PromptCost:
    totals: Counter[str] = Counter()
    redundant: Counter[str] = Counter()
    seen: set[str] = set()
    for section, line in _section_lines(brief):
        totals[section] += len(line.encode())
        unit = _repeat_unit(line)
        if unit in seen:
            redundant[section] += len(unit.encode())
        elif unit:
            seen.add(unit)

    rendered = _counts(totals.total(), redundant.total())
    return PromptCost(
        role=role,
        rendered=rendered,
        sections={name: _counts(total, redundant[name]) for name, total in totals.items()},
        provider=_provider(usage),
        estimated_tokens=(rendered.total_bytes + 3) // 4,
    )
