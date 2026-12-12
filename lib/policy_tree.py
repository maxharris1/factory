"""Risk & Invariants plus POLICY.md files along changed-file ancestry, clipped to a UTF-8 byte budget."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from lib.load import split_front_matter
from lib.markdown_items import MARKDOWN

MAX_POLICY_FILE_BYTES = 1 << 20
SEPARATOR = "\n\n"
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
    repo_root = Path(repo_root)
    text = _read_file(repo_root, (), "factory.md") if factory_md_text is None else factory_md_text
    section = _risk_section(text) if text else ""
    chunks = [("factory.md", section)] if section else []
    for parts in _ancestor_dirs(changed_files):
        policy = (_read_file(repo_root, parts, "POLICY.md") or "").strip()
        if policy:
            chunks.append(("/".join((*parts, "POLICY.md")), policy))
    return _fill_budget(chunks, max_bytes)


def _ancestor_dirs(changed_files: Iterable[str]) -> list[tuple[str, ...]]:
    dirs: set[tuple[str, ...]] = set()
    for entry in changed_files:
        path = PurePosixPath(entry)
        if not entry or "\0" in entry or path.is_absolute() or ".." in path.parts:
            continue
        parents = path.parts[:-1]
        dirs.update(parents[:depth] for depth in range(len(parents) + 1))
    return sorted(dirs, key=lambda parts: (len(parts), parts))


def _fill_budget(chunks: list[tuple[str, str]], max_bytes: int) -> PolicyContext:
    text = ""
    sources: list[str] = []
    for source, chunk in chunks:
        prefix = SEPARATOR if text else ""
        data = chunk.encode("utf-8")
        room = max_bytes - len(text.encode("utf-8")) - len(prefix)
        if len(data) <= room:
            text += prefix + chunk
            sources.append(source)
            continue
        clipped = data[: max(room, 0)].decode("utf-8", errors="ignore")
        if clipped:
            text += prefix + clipped
            sources.append(source)
        return PolicyContext(text=text, sources=tuple(sources), truncated=True)
    return PolicyContext(text=text, sources=tuple(sources))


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
        if token.type == "heading_open"
        and token.markup == "##"
        and token.level == 0
        and token.map
    ]
    for position, (index, heading_map) in enumerate(h2s):
        if RISK_TITLE.fullmatch(tokens[index + 1].content):
            end = h2s[position + 1][1][0] if position + 1 < len(h2s) else None
            return "\n".join(text.split("\n")[heading_map[1] : end]).strip()
    return ""


def _read_file(repo_root: Path, dir_parts: tuple[str, ...], name: str) -> str | None:
    try:
        dir_fd = os.open(repo_root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        for part in dir_parts:
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_POLICY_FILE_BYTES + 1)
    if len(data) > MAX_POLICY_FILE_BYTES or b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None
