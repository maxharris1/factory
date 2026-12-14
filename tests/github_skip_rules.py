from __future__ import annotations

import re
from collections.abc import Sequence

BRACKET_DIRECTIVE = re.compile(
    r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]",
    re.IGNORECASE,
)
# GitHub's documented trailer rule requires two empty lines before a final
# `skip-checks: true` or `skip-checks:true` line.
SKIP_CHECKS_TRAILER = re.compile(
    r"\n\n\nskip-checks: ?true\Z",
    re.IGNORECASE,
)


def has_bracket_directive(message: str) -> bool:
    return BRACKET_DIRECTIVE.search(message) is not None


def skips_workflows(message: str) -> bool:
    normalized = message.replace("\r\n", "\n").rstrip("\n")
    return bool(
        BRACKET_DIRECTIVE.search(normalized)
        or SKIP_CHECKS_TRAILER.search(normalized)
    )


def default_squash(messages: Sequence[str]) -> str:
    non_empty = [message.strip() for message in messages if message.strip()]
    if not non_empty:
        return ""
    if len(non_empty) == 1:
        return non_empty[0]
    return "\n\n".join(f"* {message}" for message in non_empty)
