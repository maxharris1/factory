from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def spec_files() -> list[Path]:
    guides = sorted((DOCS / "architecture").glob("*.md"))
    return [DOCS / "SPEC.md", *guides, *sorted((DOCS / "archive").glob("SPEC*.md"))]


def spec_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in spec_files())


def doc_text(name: str) -> str:
    return spec_text() if name == "docs/SPEC.md" else (ROOT / name).read_text(encoding="utf-8")
