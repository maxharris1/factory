import re
import subprocess
from pathlib import Path

import pytest

from lib.brief.skills import SKILL_SCOPES
from lib.handoff import parse_header_line
from lib.pstack_pin import HEADLESS_PSTACK_SKILLS, ROOT, load_pin, verify_pin

FACTORY = Path("skills") / "factory"
BUILDER = FACTORY / "factory-builder" / "SKILL.md"
REVIEWER = FACTORY / "factory-reviewer" / "SKILL.md"
CODEX = FACTORY / "harness" / "codex.md"
CLAUDE_ADAPTER = Path("skills") / "pstack" / "docs" / "harness" / "claude-code.md"

REQUIRED_PATHS = {
    BUILDER: {
        "skills/poteto-mode/SKILL.md",
        "skills/poteto-mode/playbooks/opening-a-pr.md",
        "skills/poteto-mode/playbooks/feature.md",
        "skills/poteto-mode/playbooks/autopilot-full.md",
        "skills/tdd/SKILL.md",
        "skills/principle-prove-it-works/SKILL.md",
        "agents/comment-sicko.md",
        "docs/harness/claude-code.md",
    },
    REVIEWER: {
        "skills/poteto-mode/SKILL.md",
        "skills/principle-prove-it-works/SKILL.md",
        "skills/poteto-mode/playbooks/autopilot-full.md",
        "skills/poteto-mode/playbooks/shipping.md",
        "docs/harness/claude-code.md",
    },
    CODEX: {
        "docs/harness/claude-code.md",
        "agents/poteto-agent.md",
        "agents/comment-sicko.md",
    },
}

PSTACK_REF = re.compile(r"<pstack>/([^\s`|]+)")
KIT_REF = re.compile(r"<kit>/([^\s`|]+)")
HEADER = re.compile(r"<!--\s*orch:v1\b.*?-->")
TABLE_HEADER = "| pstack says | factory job does | why |"
QUOTE = re.compile(r'"([^"]+)"')


def read(rel: Path) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def collapse(text: str) -> str:
    return " ".join(text.split())


def pstack_refs(text: str) -> set[str]:
    refs = (ref.rstrip(".,;:)") for ref in PSTACK_REF.findall(text))
    return {ref for ref in refs if "<" not in ref}


def mapping_rows(rel: Path) -> list[list[str]]:
    lines = read(rel).rstrip("\n").splitlines()
    start = max(i for i, line in enumerate(lines) if line.strip() == TABLE_HEADER)
    table = lines[start:]
    assert all(line.startswith("|") for line in table), f"{rel}: text follows the mapping table"
    assert re.fullmatch(r"\|( *-+ *\|){3}", table[1].replace(" ", "")), f"{rel}: bad separator"
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in table[2:]]
    assert rows, f"{rel}: mapping table has no rows"
    return rows


@pytest.mark.parametrize("rel", sorted(REQUIRED_PATHS), ids=str)
def test_every_named_pstack_file_is_in_the_pin(rel: Path) -> None:
    pinned = load_pin(ROOT).hashes()
    refs = pstack_refs(read(rel))
    missing = REQUIRED_PATHS[rel] - refs
    assert not missing, f"{rel} does not name {sorted(missing)}"
    for ref in sorted(refs):
        assert ref in pinned, f"{rel} names <pstack>/{ref}, which is not in skills/skills.lock"
        assert (ROOT / "skills" / "pstack" / ref).is_file(), f"<pstack>/{ref} is not on disk"


@pytest.mark.parametrize("rel", [BUILDER, REVIEWER], ids=str)
def test_skill_frontmatter_and_size(rel: Path) -> None:
    text = read(rel)
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, f"{rel} has no frontmatter"
    assert f"name: {rel.parent.name}" in match.group(1).splitlines()
    assert any(line.startswith("description: ") for line in match.group(1).splitlines())
    assert 40 <= len(text.splitlines()) <= 80, f"{rel} has {len(text.splitlines())} lines"


@pytest.mark.parametrize("rel", [BUILDER, REVIEWER], ids=str)
def test_mapping_table_quotes_the_pinned_line(rel: Path) -> None:
    pinned = load_pin(ROOT).hashes()
    for row in mapping_rows(rel):
        assert len(row) == 3 and all(row), f"{rel}: row needs three cells: {row}"
        refs = pstack_refs(row[0])
        quotes = QUOTE.findall(row[0])
        assert len(refs) == 1, f"{rel}: row must name one <pstack>/ file: {row[0]}"
        assert quotes, f"{rel}: row must quote the pstack line: {row[0]}"
        (ref,) = refs
        assert ref in pinned, f"{rel}: <pstack>/{ref} is not in skills/skills.lock"
        source = collapse(read(Path("skills") / "pstack" / ref))
        for quote in quotes:
            assert collapse(quote) in source, f"{rel}: {quote!r} is not in <pstack>/{ref}"


@pytest.mark.parametrize("rel", sorted(REQUIRED_PATHS), ids=str)
def test_orch_headers_parse(rel: Path) -> None:
    for header in HEADER.findall(read(rel)):
        parse_header_line(header)


def test_skills_show_parseable_handoff_headers() -> None:
    assert HEADER.search(read(BUILDER)), "builder skill shows no orch:v1 header"
    assert HEADER.search(read(REVIEWER)), "reviewer skill shows no orch:v1 header"


def test_codex_adapter_follows_the_claude_adapter_shape() -> None:
    def headings(rel: Path) -> list[str]:
        return [line for line in read(rel).splitlines() if line.startswith("## ")]

    assert headings(CODEX) == headings(CLAUDE_ADAPTER)
    assert read(CODEX).startswith("# pstack in Codex\n")
    assert "Skipped in Codex: <step>. <reason>." in read(CODEX)


ROUTERS_AND_ADAPTER = (BUILDER, REVIEWER, CODEX)

STALE = {
    "plan ticket id": r"\bT\d{1,3}\b",
    "figure-it-out for every job": r"[Aa]lways[^.\n|]*figure-it-out|figure-it-out[^.\n|]*\balways\b|Careful playbook always",
    "no force-push": r"no force-push",
    "model map ticket": r"model map is",
    "helpers on the reviewer's own model": r"\bown model\b",
    "unclear intent sent to BLOCKED": r"intent[^.\n|]*BLOCKED|BLOCKED[^.\n|]*intent",
    "a kit path outside the pinned tree": r"(?<!<kit>/)skills/cursor-team-kit/",
    "a rule a later ticket will write": r"will spell this",
    "a second title shape": r"Title is `#<issue>: type\(scope\): subject`, for example",
}


@pytest.mark.parametrize("rel", ROUTERS_AND_ADAPTER, ids=str)
@pytest.mark.parametrize("name", sorted(STALE))
def test_no_stale_phrase(rel: Path, name: str) -> None:
    found = re.search(STALE[name], read(rel))
    assert not found, f"{rel}: {name}: {found.group(0)!r}"


TITLE = "#<issue>: type(scope): subject"
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n")
TITLE_WORD = re.compile(r"\btitles?\b", re.I)
TITLE_TEXT = re.compile(r"\btitles?\b(?:\s+is|\s*:)\s*(.+)", re.I)
TEMPLATE = re.compile(r"[^`\n|]*(?:type\(scope\)|#<issue>:)[^`\n|]*")


def instruction_text(text: str) -> str:
    lines = (line.split("|", 2)[-1] if line.startswith("|") else line for line in text.splitlines())
    return "\n".join(lines)


def title_shapes(text: str) -> set[str]:
    text = instruction_text(text)
    shapes = {shape.strip() for shape in TEMPLATE.findall(text)}
    for sentence in SENTENCE.split(text):
        if not TITLE_WORD.search(sentence):
            continue
        spans = re.findall(r"`([^`]+)`", sentence)
        if spans:
            shapes.update(span.strip() for span in spans)
        elif match := TITLE_TEXT.search(sentence):
            shapes.add(match.group(1).strip().rstrip("."))
    return shapes


def other_title_shapes(text: str) -> set[str]:
    return title_shapes(text) - {TITLE}


def before_table(rel: Path, line: str) -> str:
    text = read(rel)
    if rel == CODEX:
        return f"{text}\n{line}\n"
    start = text.rindex(TABLE_HEADER)
    return f"{text[:start]}{line}\n\n{text[start:]}"


def test_builder_gives_the_title_shape() -> None:
    assert f"`{TITLE}`" in read(BUILDER)
    assert title_shapes(read(BUILDER)) == {TITLE}


@pytest.mark.parametrize("rel", ROUTERS_AND_ADAPTER, ids=str)
def test_every_title_shape_starts_with_the_issue_prefix(rel: Path) -> None:
    shapes = other_title_shapes(read(rel))
    assert not shapes, f"{rel}: a title shape other than {TITLE!r}: {sorted(shapes)}"


@pytest.mark.parametrize("rel", ROUTERS_AND_ADAPTER, ids=str)
@pytest.mark.parametrize(
    "line",
    [
        "The PR title is `type(scope): subject`.",
        "Use a Conventional Commits title, `fix(router): drop the stale row`.",
        "Titles follow `type(scope): subject`, no trailing period.",
        "Title: fix the bug",
        "The PR title is `#<issue>: subject`.",
        "Title: #<issue>: fix the bug",
        "Write `type(scope): subject` for the PR.",
    ],
)
def test_title_guard_rejects_a_shape_without_the_full_prefix(rel: Path, line: str) -> None:
    assert other_title_shapes(before_table(rel, line)), f"{rel}: guard missed {line!r}"


def test_builder_states_the_owner_duties() -> None:
    text = collapse(read(BUILDER))
    for phrase in (
        "Autopilot-full step 2",
        "`--force-with-lease`",
        "<pstack>/agents/comment-sicko.md",
        "<pstack>/skills/principle-prove-it-works/SKILL.md",
        "skills/factory/headless-engineering/SKILL.md",
        "skills/factory/headless-plan/SKILL.md",
        "checks for the touched paths",
    ):
        assert phrase in text, f"builder does not say {phrase!r}"
    assert "<kit>/deslop/SKILL.md" not in text


def test_a_worker_declared_lost_cannot_overwrite_its_replacement_with_the_builders_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "t@example.invalid")

    def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)

    def commit(cwd: Path, name: str) -> str:
        (cwd / name).write_text(name)
        assert git(cwd, "add", name).returncode == 0
        assert git(cwd, "commit", "-q", "-m", name).returncode == 0
        return git(cwd, "rev-parse", "HEAD").stdout.strip()

    origin, lost, replacement = (tmp_path / name for name in ("origin.git", "lost", "replacement"))
    git(tmp_path, "init", "-q", "--bare", "-b", "ticket", str(origin))
    git(tmp_path, "init", "-q", "-b", "ticket", str(lost))
    git(lost, "remote", "add", "origin", str(origin))
    start = commit(lost, "start")
    assert git(lost, "push", "-q", "origin", "ticket").returncode == 0
    assert git(tmp_path, "clone", "-q", str(origin), str(replacement)).returncode == 0

    [push] = re.findall(r"`git (push --force-with-lease[^`]*)`", collapse(read(BUILDER)))
    argv = push.replace("<branch>", "ticket").replace("<sha>", start).split()
    assert git(replacement, "commit", "-q", "--amend", "-m", "rebased").returncode == 0
    newer = commit(replacement, "newer")
    assert git(replacement, *argv).returncode == 0

    commit(lost, "older")
    assert git(lost, "fetch", "-q", "origin").returncode == 0
    lease = git(lost, *argv)
    assert lease.returncode != 0 and "(stale info)" in lease.stderr
    assert git(origin, "rev-parse", "ticket").stdout.strip() == newer

    # A rejection for another reason does not mean that a replacement exists.
    hook = origin / "hooks/pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    commit(replacement, "refused")
    refused = git(replacement, *push.replace("<branch>", "ticket").replace("<sha>", newer).split())
    assert refused.returncode != 0 and "stale info" not in refused.stderr
    assert "rejected as `stale info`" in collapse(read(BUILDER))


def test_builder_routes_through_curated_headless_skills() -> None:
    text = read(BUILDER)
    pinned = load_pin(ROOT).factory_hashes()
    for skill in ("headless-engineering/SKILL.md", "headless-plan/SKILL.md"):
        assert f"skills/factory/{skill}" in text
        assert (ROOT / "skills/factory" / skill).is_file()
        assert skill in pinned
    assert "skills/factory/headless-review/SKILL.md" in read(REVIEWER)
    assert "headless-review/SKILL.md" in pinned


def test_reviewer_is_the_verifier_and_the_brief_owns_the_rules() -> None:
    text = collapse(read(REVIEWER))
    for phrase in ("Autopilot-full step 4", "Shipping step 1", "The brief decides what blocks"):
        assert phrase in text, f"reviewer does not say {phrase!r}"
    for restated in ("## Round 2", "## Same problem twice", "## BLOCKED", "repeat=", "unsat="):
        assert restated not in text, f"reviewer restates the brief's rule: {restated!r}"


@pytest.mark.parametrize("rel", [BUILDER, REVIEWER], ids=str)
def test_routers_defer_models_and_unclear_intent_to_the_brief(rel: Path) -> None:
    text = collapse(read(rel))
    assert "models from the brief's model lines" in text, f"{rel}: helper models"
    assert re.search(r"intent[^.]*`questions` handoff", text), f"{rel}: unclear intent"


@pytest.mark.parametrize("rel", ROUTERS_AND_ADAPTER, ids=str)
def test_every_named_kit_file_is_in_the_pin(rel: Path) -> None:
    pinned = load_pin(ROOT).kit_hashes()
    for ref in sorted({ref.rstrip(".,;:)") for ref in KIT_REF.findall(read(rel))}):
        assert ref in pinned, f"{rel} names <kit>/{ref}, which is not in skills/skills.lock"
        assert (ROOT / "skills" / "cursor-team-kit" / ref).is_file(), f"<kit>/{ref} is not on disk"


FACTORY_HARNESS_ADAPTERS = (
    "harness/codex.md",
    "harness/cursor.md",
    "harness/gemini.md",
)


@pytest.mark.parametrize("rel", [BUILDER, REVIEWER], ids=str)
def test_routers_register_all_factory_harness_adapters_and_pin_them(rel: Path) -> None:
    text = read(rel)
    pinned = load_pin(ROOT).factory_hashes()
    for adapter in FACTORY_HARNESS_ADAPTERS:
        full_path = f"skills/factory/{adapter}"
        assert full_path in text, f"{rel} does not register {full_path}"
        assert (ROOT / full_path).is_file(), f"{full_path} is not on disk"
        assert adapter in pinned, f"{adapter} is not in skills/skills.lock"


@pytest.mark.parametrize("rel", [BUILDER, REVIEWER], ids=str)
def test_routers_state_headless_mode_precedence_and_forbid_interactive_ide_skills(rel: Path) -> None:
    raw = read(rel)
    text = collapse(raw)
    assert "headless" in text.lower(), f"{rel} does not state headless-mode precedence"
    assert (
        "never invoke a vendored pstack skill this router does not name, `shipping.md`, or `AskQuestion`"
        in text
    ), f"{rel} does not carry the general headless skill guard"
    for removed in ("arena", "in-your-own-words", "skills/interrogate"):
        assert removed not in raw, f"{rel} still names uninstalled skill {removed!r}"


def test_headless_pstack_allowlist_matches_brief_skills_and_routers() -> None:
    referenced: set[str] = set()
    for rel in (BUILDER, REVIEWER):
        for ref in pstack_refs(read(rel)):
            if ref.startswith("skills/"):
                referenced.add(ref.split("/", 2)[1])
    for scope in SKILL_SCOPES.values():
        for item in scope.files:
            if item.section == "files" and item.rel.startswith("skills/"):
                referenced.add(item.rel.split("/", 2)[1])
    assert HEADLESS_PSTACK_SKILLS == referenced


def test_verify_pin_passes_with_zero_errors() -> None:
    assert verify_pin(ROOT) == []
