"""The repo's Risk & Invariants policy text, clipped to a UTF-8 byte budget."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from lib.load import split_front_matter
from lib.markdown_items import MARKDOWN

MAX_FACTORY_MD_BYTES = 1 << 20
RISK_TITLE = re.compile(r"risk\s*&\s*invariants", re.IGNORECASE)


@dataclass(frozen=True)
class PolicyContext:
    text: str = ""
    sources: tuple[str, ...] = ()
    truncated: bool = False


def load_policy_context(
    repo_root: str | Path,
    changed_files: Iterable[str] = (),
    *,
    factory_md_text: str | None = None,
    max_bytes: int = 8192,
) -> PolicyContext:
    if max_bytes < 0:
        raise ValueError("max_bytes must be >= 0")
    text = _read_factory_md(Path(repo_root)) if factory_md_text is None else factory_md_text
    section = _risk_section(text) if text else ""
    if not section:
        return PolicyContext()
    data = section.encode("utf-8")
    clipped = data[:max_bytes].decode("utf-8", errors="ignore")
    return PolicyContext(
        text=clipped,
        sources=("factory.md",) if clipped else (),
        truncated=len(data) > max_bytes,
    )


def _risk_section(text: str) -> str:
    try:
        _, text = split_front_matter(text)
    except ValueError:
        pass
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    tokens = MARKDOWN.parse(text)
    h2s = [
        (index, token.map)
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.tag == "h2" and token.level == 0 and token.map
    ]
    for position, (index, heading_map) in enumerate(h2s):
        if tokens[index].markup == "##" and RISK_TITLE.fullmatch(tokens[index + 1].content):
            end = h2s[position + 1][1][0] if position + 1 < len(h2s) else None
            return "\n".join(text.split("\n")[heading_map[1] : end]).strip()
    return ""


def _read_factory_md(repo_root: Path) -> str | None:
    try:
        dir_fd = os.open(repo_root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        fd = os.open("factory.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_FACTORY_MD_BYTES + 1)
    if len(data) > MAX_FACTORY_MD_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
