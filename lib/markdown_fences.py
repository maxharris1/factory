"""Canonical CommonMark fenced code block line filter.

Created to eliminate recurring non-CommonMark fence regex bugs (such as `^\\s*` or
`^[ \\t]*` treating 4-space indented lines as fences) observed across ablation
replicates and duplicated ad-hoc regexes across `lib/`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def non_fenced_lines(text: str) -> Iterator[str]:
    """Yield lines outside CommonMark fenced code blocks (0-3 leading spaces, ``` or ~~~)."""
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        match = FENCE_OPEN.match(line)
        if fence_char is not None:
            if (
                match is not None
                and match.group(1)[0] == fence_char
                and len(match.group(1)) >= fence_len
                and not match.group(2).strip()
            ):
                fence_char = None
                fence_len = 0
            continue
        if match is not None:
            marker, info = match.group(1), match.group(2)
            # CommonMark: info strings for backtick code blocks cannot contain backticks.
            if marker[0] == "`" and "`" in info:
                yield line
                continue
            fence_char = marker[0]
            fence_len = len(marker)
            continue
        yield line
