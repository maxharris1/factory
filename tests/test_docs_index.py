import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.spec_docs import DOCS, ROOT

SPEC = DOCS / "SPEC.md"
GUIDES = sorted((DOCS / "architecture").glob("*.md"))
CHECKED = sorted({
    SPEC,
    *(DOCS / "architecture").rglob("*.md"),
    *(DOCS / "archive").rglob("*.md"),
    ROOT / "README.md",
    DOCS / "decisions" / "README.md",
    DOCS / "decisions" / "118-extra-round-after-handoff.md",
    DOCS / "qa-onboarding.md",
    DOCS / "AUT0-CLEANUP.md",
    DOCS / "F2-03-RUNNER-CHECKLIST.md",
})

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
CODE_SPAN = re.compile(r"(`+)(.+?)\1")
INLINE_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]*)>?(?:\s+\"[^\"]*\")?\s*\)")
REFERENCE = re.compile(r"^ {0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)")
HTML_ANCHOR = re.compile(r"<a\s[^>]*\bname=\"([^\"]+)\"|\bid=\"([^\"]+)\"")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass(frozen=True)
class Doc:
    path: Path
    headings: tuple[tuple[int, str], ...]
    slugs: frozenset[str]
    links: tuple[str, ...]


def heading_text(raw: str) -> str:
    text = CODE_SPAN.sub(lambda m: m.group(2), raw)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"(\*+|_+)(\S(?:.*?\S)?)\1", r"\2", text)


def slug(text: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading_text(text).strip().lower()).replace(" ", "-")


def prose_lines(text: str) -> list[str]:
    lines: list[str] = []
    fence = ""
    for line in text.splitlines():
        match = FENCE.match(line)
        if fence:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not line.strip(" `~"):
                fence = ""
        elif match and not (match.group(1)[0] == "`" and "`" in line[match.end():]):
            fence = match.group(1)
        else:
            lines.append(line)
    return lines


@cache
def parse(path: Path) -> Doc:
    headings: list[tuple[int, str]] = []
    slugs: set[str] = set()
    seen: dict[str, int] = {}
    links: list[str] = []
    for line in prose_lines(path.read_text(encoding="utf-8")):
        if match := HEADING.match(line):
            base = slug(match.group(2))
            count = seen.get(base, 0)
            seen[base] = count + 1
            name = f"{base}-{count}" if count else base
            headings.append((len(match.group(1)), name))
            slugs.add(name)
        slugs.update(a or b for a, b in HTML_ANCHOR.findall(line))
        bare = CODE_SPAN.sub("", line)
        if match := REFERENCE.match(bare):
            links.append(match.group(1))
        links.extend(INLINE_LINK.findall(bare))
    return Doc(path, tuple(headings), frozenset(slugs), tuple(links))


def broken(doc: Doc) -> list[str]:
    errors = []
    for link in doc.links:
        if not link or SCHEME.match(link):
            continue
        target, _, anchor = link.partition("#")
        file = (doc.path.parent / unquote(target)).resolve() if target else doc.path
        if not file.exists():
            errors.append(f"{link}: no such file")
        elif anchor and file.suffix == ".md" and unquote(anchor) not in parse(file).slugs:
            errors.append(f"{link}: no heading #{anchor} in {file.relative_to(ROOT)}")
    return errors


def spec_links() -> set[str]:
    return {link.removeprefix("./") for link in parse(SPEC).links}


@pytest.mark.parametrize("path", CHECKED, ids=lambda p: str(p.relative_to(ROOT)))
def test_relative_links_and_anchors_resolve(path):
    assert broken(parse(path)) == []


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.name)
def test_every_guide_is_linked_from_the_spec_index(guide):
    target = f"architecture/{guide.name}"
    assert any(link.partition("#")[0] == target for link in spec_links()), f"docs/SPEC.md has no link to {target}"


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.name)
def test_every_guide_section_has_an_index_link(guide):
    links = spec_links()
    sections = [name for level, name in parse(guide).headings if level in (2, 3)]
    assert [name for name in sections if f"architecture/{guide.name}#{name}" not in links] == []
