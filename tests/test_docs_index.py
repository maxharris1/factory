import re
import subprocess
import sys
from dataclasses import dataclass
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml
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
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


class HtmlAnchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.anchors.update(value for name, value in attrs if value and (name == "id" or (name, tag) == ("name", "a")))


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
    html = HtmlAnchors()
    links = [ref["href"] for ref in env.get("references", {}).values()]
    for i, token in enumerate(tokens):
        if token.type == "heading_open":
            levels.append(int(token.tag[1]))
            texts.append(rendered_text(tokens[i + 1]))
        for t in [token, *(token.children or [])]:
            if t.type in ("html_block", "html_inline"):
                html.feed(t.content)
            elif t.type == "link_open":
                links.append(t.attrs["href"])
            elif t.type == "image":
                links.append(t.attrs["src"])
    html.close()
    slugs = github_slugs(texts)
    return Doc(path, tuple(zip(levels, slugs)), frozenset(slugs) | html.anchors, tuple(dict.fromkeys(links)))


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


THE_GUIDES = ("config", "handoff-format", "overview", "qa", "routing", "security", "statechart")
ARCHIVES = ("PLAN-2026-11.md", "SPEC-checklists-2026-11.md", "SPEC-decisions-2026-11-10.md")
README_SECTIONS = {
    "5": "architecture/handoff-format.md#5-handoff-comment-format",
    "6": "architecture/config.md#6-factorymd-schema",
    "7": "architecture/config.md#7-orchyml-schema",
    "13": "architecture/routing.md#13-phase-2-later-add-ons",
}


def test_the_seven_guides_exist_and_the_index_links_each():
    assert [g.stem for g in GUIDES] == list(THE_GUIDES)
    linked = {link.partition("#")[0] for link in spec_links()}
    assert [g for g in THE_GUIDES if f"architecture/{g}.md" not in linked] == []


def test_the_index_links_the_three_archive_files():
    linked = {link.partition("#")[0] for link in spec_links()}
    assert [a for a in ARCHIVES if f"archive/{a}" not in linked] == []


def test_the_index_is_under_150_lines():
    assert len(SPEC.read_text(encoding="utf-8").splitlines()) < 150


@pytest.mark.parametrize("section", README_SECTIONS)
def test_readme_links_the_guide_for_each_section_it_cites(section):
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(rf"\[[^\]]*\]\(docs/{re.escape(README_SECTIONS[section])}\) section {section}\b", text)
    assert f"docs/SPEC.md section {section}" not in text and f"(docs/SPEC.md) section {section}" not in text


def test_readme_still_names_the_index():
    assert "[docs/SPEC.md](docs/SPEC.md)" in (ROOT / "README.md").read_text(encoding="utf-8")


DIRECTION = re.compile(r'"([^"]+)" (below|above)')


def stale_directions(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    errors = []
    for i, line in enumerate(lines):
        for name, way in DIRECTION.findall(line):
            ahead = lines[i + 1:] if way == "below" else lines[:i]
            target = re.compile(rf"^(#+ |\s*- \*\*).*{re.escape(name)}|\[[^\]]*{re.escape(name)}[^\]]*\]\((?!#)")
            if not any(target.search(other) for other in ahead):
                errors.append(f"{path.relative_to(ROOT)}:{i + 1}: nothing named {name!r} {way}")
    return errors


@pytest.mark.parametrize("path", CHECKED, ids=lambda p: str(p.relative_to(ROOT)))
def test_quoted_below_and_above_find_their_target(path):
    assert stale_directions(path) == []


def write_doc(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_an_index_link_above_does_not_answer_a_below(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    doc = write_doc(tmp_path / "doc.md", '[Devices](guide.md#devices)\n\nSee "Devices" below.\n')
    assert stale_directions(doc) == ["doc.md:3: nothing named 'Devices' below"]
    write_doc(doc, 'See "Devices" below.\n\n"Devices" is [Devices](guide.md#devices).\n')
    assert stale_directions(doc) == []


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


@pytest.mark.parametrize("anchor", ['<!-- id="example" -->', '<span data-id="example">text</span>', '<p>id="example"</p>', '<span name="example">x</span>'])
def test_text_that_only_looks_like_an_anchor_is_not_an_anchor(tmp_path, monkeypatch, anchor):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    doc = write_doc(tmp_path / "doc.md", f"{anchor}\n\n[Section](#example)\n")
    assert broken(parse(doc)) == ["#example: no heading #example in doc.md"]


@pytest.mark.parametrize("anchor", ["<a id='real'></a>", '<a id="real"></a>', "<a id=real></a>", '<div ID="real">\n\ntext\n\n</div>', "Inline <span class=x id='real'>here</span>.", "<a name='real'></a>"])
def test_html_element_id_is_an_anchor(tmp_path, monkeypatch, anchor):
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    doc = write_doc(tmp_path / "doc.md", f"{anchor}\n\n[Section](#real)\n")
    assert broken(parse(doc)) == []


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


def test_move_check_runs_against_every_spec_destination():
    command = "scripts/move_check.py --base HEAD --from docs/SPEC.md --to docs/SPEC.md docs/architecture docs/archive"
    result = subprocess.run([sys.executable, *command.split()], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "missing lines: 0" in result.stdout


def front_matter_values(node, key: str) -> list:
    if isinstance(node, dict):
        return [v for k, v in node.items() if k == key] + [found for v in node.values() for found in front_matter_values(v, key)]
    if isinstance(node, list):
        return [found for v in node for found in front_matter_values(v, key)]
    return []


def repo_policy_claims(text: str) -> list[str]:
    return [claim for sentence in re.findall(r"This repo sets ([^.]*(?:\.[^\s.][^.]*)*)\.", text) for claim in re.findall(r"`([^`]+)`", sentence)]


def wrong_policy_claims(front: dict, claims: list[str]) -> list[str]:
    wrong = []
    for claim in claims:
        parsed = yaml.safe_load(claim)
        if not isinstance(parsed, dict) or len(parsed) != 1:
            wrong.append(f"{claim} is not one `key: value` setting")
            continue
        (key, value), = parsed.items()
        if front_matter_values(front, key) != [value]:
            wrong.append(f"{claim} but factory.md has {front_matter_values(front, key)}")
    return wrong


def test_config_guide_states_this_repos_actual_settings():
    front = yaml.safe_load((ROOT / "factory.md").read_text(encoding="utf-8").split("---\n")[1])
    claims = repo_policy_claims((DOCS / "architecture" / "config.md").read_text(encoding="utf-8"))
    assert len(claims) >= 10
    assert wrong_policy_claims(front, claims) == []


def archive_descriptions() -> dict[str, str]:
    text = SPEC.read_text(encoding="utf-8")
    return dict(re.findall(r"^- \[archive/([^\]]+)\]\([^)]+\): (.+)$", text, re.M))


def test_the_archive_index_describes_the_whole_decision_log():
    days = {int(d) for d in re.findall(r"^\| Nov (\d+) ", (DOCS / "archive" / "SPEC-decisions-2026-11-10.md").read_text(encoding="utf-8"), re.M)}
    description = archive_descriptions()["SPEC-decisions-2026-11-10.md"]
    claimed = {int(d) for d in re.findall(r"2026-11-(\d\d)", description)}
    assert days and (not claimed or claimed == days), f"{description!r} names {sorted(claimed)}; the log has rows from Nov {min(days)} to Nov {max(days)}"
    assert "November" in description or "2026-11" in description


def test_a_bare_policy_claim_is_named_not_crashed_on():
    claims = repo_policy_claims("This repo sets `qa` in report mode with `visual_hold: false`.")
    assert wrong_policy_claims({"qa": {"visual_hold": False}}, claims) == ["qa is not one `key: value` setting"]
