"""Keep the project entry points small and the guide navigable offline."""
from pathlib import Path
from urllib.parse import unquote, urlsplit

from lib.markdown_items import MARKDOWN

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "knowledge-base"
INDEX = GUIDE / "README.md"


def _local_links(page: Path) -> set[Path]:
    paths = set()
    for token in MARKDOWN.parse(page.read_text(encoding="utf-8")):
        for inline in token.children or ():
            if inline.type != "link_open":
                continue
            url = urlsplit(inline.attrGet("href") or "")
            if url.scheme or url.netloc or not url.path:
                continue
            relative = Path(unquote(url.path))
            target = (page.parent / relative).resolve()
            assert not relative.is_absolute() and target.is_relative_to(ROOT), (page.name, relative)
            assert target.is_file(), (page.name, relative)
            paths.add(target)
    return paths


def test_project_entry_points_share_one_index() -> None:
    for name in ("AGENTS.md", "CLAUDE.md", "README.md"):
        entry = ROOT / name
        assert INDEX in _local_links(entry), name
        if name != "README.md":
            assert len(entry.read_text(encoding="utf-8").encode()) <= 1024, name


def test_guide_pages_are_discoverable_and_cite_local_evidence() -> None:
    topics = {GUIDE / f"{name}.md" for name in (
        "VISION", "ARCHITECTURE", "DECISIONS", "ROADMAP", "EVALUATIONS", "OPERATIONS",
    )}
    pages = set(GUIDE.glob("*.md")) - {INDEX}
    assert topics <= pages <= _local_links(INDEX)
    for page in pages:
        targets = _local_links(page)
        assert INDEX in targets, page.name
        assert any(not target.is_relative_to(GUIDE) for target in targets), page.name
