import re
import sys
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import unquote

import pytest
from markdown_it import MarkdownIt
from markdown_it.token import Token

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

MARKDOWN = MarkdownIt("commonmark").enable(["table", "strikethrough"])
HTML_ANCHOR = re.compile(r"<a\s[^>]*\bname=\"([^\"]+)\"|\bid=\"([^\"]+)\"")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass(frozen=True)
class Doc:
    path: Path
    headings: tuple[tuple[int, str], ...]
    slugs: frozenset[str]
    links: tuple[str, ...]


def rendered_text(inline: Token) -> str:
    kept = [t for t in inline.children if t.type in ("text", "code_inline", "softbreak")]
    return "".join(" " if t.type == "softbreak" else t.content for t in kept)


def github_slugs(texts: list[str]) -> list[str]:
    taken: dict[str, int] = {}
    slugs = []
    for text in texts:
        base = name = re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")
        while name in taken:
            taken[base] += 1
            name = f"{base}-{taken[base]}"
        taken[name] = 0
        slugs.append(name)
    return slugs


@cache
def parse(path: Path) -> Doc:
    env: dict = {}
    tokens = MARKDOWN.parse(path.read_text(encoding="utf-8"), env)
    levels: list[int] = []
    texts: list[str] = []
    anchors: set[str] = set()
    links = [ref["href"] for ref in env.get("references", {}).values()]
    for i, token in enumerate(tokens):
        if token.type == "heading_open":
            levels.append(int(token.tag[1]))
            texts.append(rendered_text(tokens[i + 1]))
        for t in [token, *(token.children or [])]:
            if t.type in ("html_block", "html_inline"):
                anchors.update(a or b for a, b in HTML_ANCHOR.findall(t.content))
            elif t.type == "link_open":
                links.append(t.attrs["href"])
            elif t.type == "image":
                links.append(t.attrs["src"])
    slugs = github_slugs(texts)
    return Doc(path, tuple(zip(levels, slugs)), frozenset(slugs) | anchors, tuple(dict.fromkeys(links)))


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


def write_doc(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_link_after_a_code_span_that_crosses_a_line_is_checked(tmp_path):
    doc = write_doc(tmp_path / "doc.md", "and every job ended (`job-failed-2`). On the box, `orch job\nrun` ([`lib/codex_sandbox.py`](missing.py)) now adds\n")
    assert broken(parse(doc)) == ["missing.py: no such file"]


def test_link_lookalike_in_a_fence_inside_a_blockquote_is_not_a_link(tmp_path):
    doc = write_doc(tmp_path / "doc.md", "> Example:\n>\n> ```\n> [example](no-such-file.md)\n> ```\n")
    assert parse(doc).links == ()


def test_anchor_lookalike_in_a_code_span_is_not_an_anchor(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    doc = write_doc(tmp_path / "doc.md", 'Write `id="example"` here and see [Section](#example).\n\n<a id="real"></a>[Real](#real)\n')
    assert broken(parse(doc)) == ["#example: no heading #example in doc.md"]


def test_heading_slugs_follow_github(tmp_path):
    doc = write_doc(tmp_path / "doc.md", "## Foo\n## Foo-1\n## Foo\n## `job_run_state`\n## Ship *it*, [now](x.md)!\n")
    assert parse(doc).headings == ((2, "foo"), (2, "foo-1"), (2, "foo-2"), (2, "job_run_state"), (2, "ship-it-now"))


def test_each_repeated_guide_section_needs_its_own_index_link(tmp_path, monkeypatch):
    guide = write_doc(tmp_path / "architecture" / "guide.md", "## Foo\n## Foo-1\n## Foo\n")
    spec = write_doc(tmp_path / "SPEC.md", "[a](architecture/guide.md#foo) [b](architecture/guide.md#foo-1)\n")
    monkeypatch.setattr(sys.modules[__name__], "SPEC", spec)
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError, match="foo-2"):
        test_every_guide_section_has_an_index_link(guide)
