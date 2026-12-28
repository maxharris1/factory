"""Main-fix filing (issue #1061): one GitHub issue per red streak on a base branch.

Each streak's row in `feeder_main_fix` holds the issue's marker and
the title and body rendered when the streak began, so a retry after a crash
finds the issue it already filed and posts what the first red head showed.
This module decides and renders; lib/feeder.py reads GitHub and writes the row.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from lib.evidence.ci import CIEvidence, MainRed, failing_tests
from lib.feeder_gates import MAIN_FIX_LABEL

MAIN_FIX_TABLE = "feeder_main_fix"
BREAK_GLASS_LABEL = "incident:break-glass"
VERIFY_SECONDS = 3 * 3600
LOGGED_JOBS = 3
LINE_CHARS = 300
CHECKS_CHARS = 2_000
TESTS_CHARS = 3_000
_FENCE_LINE = re.compile(r"^( {0,3})(?=```|~~~)")
_RED_HEAD = re.compile(r" is (?:red|still red, now) at `([^`\s]+)`")
_RUN_LINK = re.compile(r"^- `.*`: https://github\.com/[^/\s]+/[^/\s]+/actions/runs/([0-9]+)$", re.MULTILINE)


def is_break_glass(labels: Collection[str], *, enabled: bool) -> bool:
    return enabled is True and any(label.lower() in (MAIN_FIX_LABEL, BREAK_GLASS_LABEL) for label in labels)


@dataclass(frozen=True)
class MainFixRow:
    repo: str
    base: str
    marker: str
    state: Literal["filing", "open", "closing", "closed", "closed-unfed"]
    issue: int | None
    last_head: str
    filed_at: float
    title: str
    body: str


@dataclass(frozen=True)
class MainRead:
    """green_head is the one revision the required checks all passed at and
    green_run the oldest run behind them, else both are None. A read with
    neither red nor green_run is unknown."""

    red: MainRed | None
    failed: bool
    green_run: int | None = None
    green_head: str | None = None


@dataclass(frozen=True)
class File:
    red: MainRed


@dataclass(frozen=True)
class Resume:
    row: MainFixRow


@dataclass(frozen=True)
class Retire:
    row: MainFixRow


@dataclass(frozen=True)
class Comment:
    row: MainFixRow
    red: MainRed


@dataclass(frozen=True)
class Close:
    row: MainFixRow


@dataclass(frozen=True)
class Overdue:
    row: MainFixRow


Action = File | Resume | Retire | Comment | Close | Overdue


def decide(
    row: MainFixRow | None,
    read: MainRead,
    *,
    issue_open: bool | None,
    feed_begun: bool,
    repaired_at: float | None = None,
    now: float = 0.0,
) -> tuple[Action, ...]:
    """What to do for one base, given its active row (filing, open or closing)
    and this poll's read. issue_open is None when the issue's state is unknown.
    repaired_at is when a PR fixing the row's open issue merged into the base.
    Once a build began on the issue, only a read that verifies the row ends it."""
    if read.failed:
        return (Overdue(row),) if row is not None and _overdue(row, issue_open, feed_begun, repaired_at, now) else ()
    if row is not None and row.state == "closing":
        return (Close(row),)
    if row is not None and row.state == "open" and repaired_at is not None:
        return _verify_repair(row, read, repaired_at, now)
    if read.red is None:
        if row is None:
            return ()
        if feed_begun and not verified(row, read, repaired=needs_new_head(row, issue_open, None)):
            return (Overdue(row),) if _overdue(row, issue_open, feed_begun, None, now) else ()
        if row.state == "filing" or feed_begun or issue_open is False:
            return (Retire(row),)
        return () if issue_open is None else (Close(row),)
    if row is None:
        return (File(read.red),)
    if row.state == "filing":
        return (Resume(row),)
    if issue_open is False:
        return (Retire(row), File(read.red))
    if issue_open is True and read.red.head != row.last_head:
        return (Comment(row, read.red),)
    return ()


def _verify_repair(
    row: MainFixRow, read: MainRead, repaired_at: float, now: float
) -> tuple[Action, ...]:
    """Only a verifying read retires a repaired row. A failure the row's issue
    did not cover is a new incident, filed with its own revision's checks only.
    Once VERIFY_SECONDS pass with no new run to settle it, covered red refiles
    and an unknown read is reported on the issue."""
    if read.red is None:
        if verified(row, read, repaired=True):
            return (Retire(row),)
        return (Overdue(row),) if now >= repaired_at + VERIFY_SECONDS else ()
    covered = covered_run(row)
    fresh = [
        check for check in read.red.checks
        if check.head_sha != row.last_head and int(check.run_id) > covered
    ]
    if fresh:
        head = max(fresh, key=lambda check: int(check.run_id)).head_sha
        return (Retire(row), File(MainRed(head, tuple(c for c in fresh if c.head_sha == head))))
    if now < repaired_at + VERIFY_SECONDS:
        return ()
    return (Retire(row), File(read.red))


def _overdue(
    row: MainFixRow, issue_open: bool | None, feed_begun: bool, repaired_at: float | None, now: float
) -> bool:
    """Whether a closed issue's verification is past its deadline: VERIFY_SECONDS
    after its repair merged, or after it was filed when its build began."""
    if row.state != "open" or issue_open is not False:
        return False
    if repaired_at is not None:
        return now >= repaired_at + VERIFY_SECONDS
    return feed_begun and now >= row.filed_at + VERIFY_SECONDS


def needs_new_head(row: MainFixRow, issue_open: bool | None, repaired_at: float | None) -> bool:
    """Whether green verification must be at a revision row never reported red:
    true once a repair merged into the base or while the issue's state is unread."""
    return row.state == "open" and (repaired_at is not None or issue_open is None)


def verified(row: MainFixRow, read: MainRead, *, repaired: bool) -> bool:
    """Whether read is green at one revision from runs no older than the
    failures row reported. After a repair merges, that revision must also be
    one row's issue and its comments never reported red."""
    return (
        read.red is None
        and read.green_run is not None
        and read.green_run >= covered_run(row)
        and read.green_head is not None
        and (not repaired or read.green_head not in red_heads(row))
    )


def red_heads(row: MainFixRow) -> set[str]:
    """The revisions row's issue and its comments reported red."""
    return {row.last_head, *_RED_HEAD.findall(row.body)}


def covered_run(row: MainFixRow) -> int:
    """The newest Actions run listed under any red checks the row's issue and
    its comments reported."""
    sections = [part.partition("\n## ")[0] for part in row.body.split("\n## Red checks\n")[1:]]
    return max((int(run) for section in sections for run in _RUN_LINK.findall(section)), default=0)


def marked_issue_fate(row: MainFixRow, number: int) -> Literal["feed", "hold", "close"]:
    if row.state == "filing":
        return "hold"
    return "feed" if number == row.issue else "close"


def marker(repo: str, base: str, filed_at: float) -> str:
    return f"<!-- factory-main-fix id={repo.lower()}:{base}:{filed_at} -->"


def marker_in(body: str, repo: str, base: str) -> str | None:
    """The main-fix marker for this base in an issue's body, whoever filed it."""
    prefix = re.escape(f"<!-- factory-main-fix id={repo.lower()}:{base}:")
    found = re.search(prefix + r"[0-9.e+]+ -->", body)
    return None if found is None else found[0]


def head_marker(row: MainFixRow, head: str) -> str:
    return f"<!-- factory-main-fix-head id={row.repo.lower()}:{row.base}:{row.filed_at} head={head} -->"


def overdue_marker(row: MainFixRow) -> str:
    return f"<!-- factory-main-fix-overdue id={row.repo.lower()}:{row.base}:{row.filed_at} -->"


def overdue_comment(row: MainFixRow, required: Sequence[str]) -> str:
    patterns = ", ".join(f"`{pattern}`" for pattern in required)
    return (
        f"{overdue_marker(row)}\n\nThe required checks ({patterns}) have no result on `{row.base}` "
        f"newer than the failures reported here, {VERIFY_SECONDS // 3600} hours on. The feeder keeps "
        f"other tickets on `{row.base}` waiting until they pass. Re-run the required workflows on "
        f"`{row.base}`; if they no longer start, fix the workflow.\n"
    )


def close_marker(row: MainFixRow) -> str:
    return f"<!-- factory-main-fix-close id={row.repo.lower()}:{row.base}:{row.filed_at} -->"


def close_comment(row: MainFixRow) -> str:
    return (
        f"{close_marker(row)}\n\nThe feeder found no reported failures for required checks on `{row.base}`. "
        "No build started on this issue, so the feeder is closing it.\n"
    )


def issue_title(red: MainRed) -> str:
    names = ", ".join(check.name for check in red.checks)
    return f"Main is red at {red.head[:8]}: {names}"[:200]


def issue_body(
    repo: str,
    base: str,
    required: Sequence[str],
    red: MainRed,
    evidence: CIEvidence,
    marker: str,
) -> str:
    patterns = ", ".join(f"`{pattern}`" for pattern in required)
    return _with_evidence(
        [
            marker,
            "Risk: high",
            "Plan first: no",
            "Depends on: none",
            "Type: bug-fix",
            "",
            f"`{base}` is red at `{red.head}`. The feeder starts no other ticket on `{base}` "
            "until its required checks pass. Fix the failures below.",
            "",
            "## Acceptance criteria",
            "",
            f"- The required checks ({patterns}) pass at this PR's head.",
        ],
        evidence,
    )


def head_comment(base: str, red: MainRed, evidence: CIEvidence, marker: str) -> str:
    return _with_evidence([marker, "", f"`{base}` is still red, now at `{red.head}`."], evidence)


def _with_evidence(lines: list[str], evidence: CIEvidence) -> str:
    from lib.feeder import BODY_LIMIT, _fence

    tests = dict.fromkeys(
        test for job in evidence.jobs for test in failing_tests(job.log_tail or "")
    )
    lines = [
        *lines,
        "",
        "## Red checks",
        "",
        *_bounded(
            [f"- `{_clip(job.check)}`: {job.run_url or 'no run link'}" for job in evidence.jobs],
            CHECKS_CHARS,
        ),
    ]
    if tests:
        listed = _bounded([f"- `{_clip(test)}`" for test in tests], TESTS_CHARS)
        lines += ["", "## Failing tests", "", *listed]
    lines += ["", "## Logs"]
    slots: list[tuple[int, str]] = []
    for job in evidence.jobs[:LOGGED_JOBS]:
        lines += ["", f"### `{_clip(job.check)}`", ""]
        tail = _break_fences(job.log_tail)
        if tail is None:
            lines.append("Log unavailable.")
        else:
            fence = _fence(tail)
            lines += [fence, "", fence]
            slots.append((len(lines) - 2, tail))
    if len(evidence.jobs) > LOGGED_JOBS:
        lines += ["", f"Logs are shown for the first {LOGGED_JOBS} red jobs only."]
    if slots:
        room = (BODY_LIMIT - len("\n".join(lines)) - 1) // len(slots)
        for slot, tail in slots:
            lines[slot] = _fit(tail, room)
    return "\n".join(lines) + "\n"


def _clip(text: str) -> str:
    return text if len(text) <= LINE_CHARS else text[: LINE_CHARS - 1] + "…"


def _bounded(items: Sequence[str], budget: int) -> list[str]:
    size = 0
    for count, item in enumerate(items):
        size += len(item) + 1
        if size > budget:
            return [*items[:count], f"- and {len(items) - count} more."]
    return list(items)


def _break_fences(tail: str | None) -> str | None:
    if tail is None:
        return None
    return "\n".join(_FENCE_LINE.sub(r"\1\\", line) for line in tail.splitlines())


def _fit(tail: str, room: int) -> str:
    lines = tail.splitlines()
    budget = max(0, room - len(f"[cut {len(lines)} earlier lines]") - 1)
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        if size + len(line) + 1 > budget:
            break
        kept.append(line)
        size += len(line) + 1
    if not kept and lines:
        kept = [lines[-1][max(0, len(lines[-1]) - budget):]]
    dropped = len(lines) - len(kept)
    return "\n".join([*([f"[cut {dropped} earlier lines]"] if dropped else []), *reversed(kept)])
