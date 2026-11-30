from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def spec_files() -> list[Path]:
    return [DOCS / "SPEC.md", *sorted((DOCS / "architecture").glob("*.md")), *sorted((DOCS / "archive").glob("SPEC*.md"))]


def spec_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in spec_files())
