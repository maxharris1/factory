"""The remote harness's last word: `ORCH-HANDOFF: <id|failed>`.

The rule: skip blank lines, code fences and the box runner's own
`orch job run: ...` lines; of the last MARKER_SEARCH_LINES lines left, the
last candidate decides. A candidate is a line that starts with the marker
prefix after any leading backticks. It completes only as a bare marker or a
marker in one pair of backticks; any other candidate means no completion,
even when an earlier line holds a good marker.
"""

from __future__ import annotations

import re

MARKER_PREFIX = "ORCH-HANDOFF:"
MARKER_SEARCH_LINES = 20
MARKER_LINE_LIMIT = 120
RUNNER_LOG_PREFIX = "orch job run: "
_FENCE = re.compile(r"^```[A-Za-z0-9_-]*$")
_COMMENT_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9]{1,20}|failed"
_MARKER = re.compile(rf"^(`?)ORCH-HANDOFF: ({_COMMENT_ID})\1")
_UUID_START = re.compile(r"[0-9A-Fa-f]{8}-")
_GLUED_MARKDOWN = re.compile(r"\[[^\[\]]+\]\([^()]+\)|`[^`]+`")


def _candidate_line(text: str | None) -> str | None:
    if not text:
        return None
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(RUNNER_LOG_PREFIX) or _FENCE.fullmatch(stripped):
            continue
        kept.append(stripped)
    for line in reversed(kept[-MARKER_SEARCH_LINES:]):
        if line.lstrip("`").startswith(MARKER_PREFIX):
            return line
    return None


def marker_line(text: str | None) -> str | None:
    """The candidate line that decides `text`, stripped and cut, or None."""
    line = _candidate_line(text)
    return None if line is None else line[:MARKER_LINE_LIMIT]


def recover_glued_marker(text: str) -> str | None:
    """Recover a marker from Cursor's result text when prose is glued to it."""
    line = _candidate_line(text)
    if line is None:
        return None
    match = _MARKER.match(line)
    if match is None:
        return None
    if match.group(2).isdigit() and _UUID_START.match(line, match.start(2)):
        return None
    marker = match.group()
    suffix = line[match.end():]
    if not suffix or not (suffix[0].isalpha() or _GLUED_MARKDOWN.match(suffix)):
        return None
    return marker if _MARKER.fullmatch(marker) else None


def handoff_marker(text: str) -> str | None:
    """The comment id or `failed` that `text` ends with by the rule, or None."""
    line = marker_line(text)
    match = None if line is None else _MARKER.fullmatch(line)
    return None if match is None else match.group(2)
