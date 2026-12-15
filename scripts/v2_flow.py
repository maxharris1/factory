"""Hourly Factory V2 flow summary for a GitHub Actions step summary. Read-only.

Only numbers, fixed text and links built from numbers reach the output: no
titles, bodies, comments or label text.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.feeder_gates import parse_gate_lines  # noqa: E402
from lib.followups import split_parent  # noqa: E402
from lib.pr_title import github_source  # noqa: E402
from scripts.v2_rollout import REPO, Row, _names, _read, _recent, _time, members  # noqa: E402

ROUTING = (5153, *range(5318, 5327))
WINDOW = timedelta(hours=1)
STALE = timedelta(hours=2)
LIMIT = 12
OWNER_STATES = {"orch:state/waiting-max", "orch:state/awaiting-ok"}
CONCLUSIONS = {"success", "failure", "cancelled", "skipped", "timed_out", "action_required", "neutral", "stale"}
STATUSES = ("merged", "active", "dependency wait", "owner decision", "queued", "incomplete", "unknown")


@dataclass
class Item:
    root: int
    status: str = "unknown"
    prs: list[int] = field(default_factory=list)
    waits: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _pr(number: int) -> str:
    return f"[#{number}](https://github.com/{REPO}/pull/{number})"


def _bounded(entries: list[str]) -> str:
    if not entries:
        return "none"
    shown = ", ".join(entries[:LIMIT])
    return shown + (f", +{len(entries) - LIMIT} more" if len(entries) > LIMIT else "")


def _merged_at(row: Row) -> datetime | None:
    stamp = row["pull_request"].get("merged_at")
    return _time(stamp) if stamp else None


def _sources(rows: dict[int, Row]) -> dict[int, int]:
    """Each PR number in rows and the issue number it implements."""
    linked = {}
    for number, row in rows.items():
        if "pull_request" in row:
            source = github_source(row, REPO, str(number))
            if source:
                linked[number] = int(source[1:])
    return linked


def _main_ci(runs: list[Row], tip: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{7,40}", tip):
        return "Main CI unknown: unreadable head."
    head = f"Main `{tip[:12]}`"
    current = next((r for r in runs if r["head_sha"] == tip), None)
    if current is None:
        evidence = "no CI run on this head yet"
    else:
        result = current["conclusion"] if current["conclusion"] in CONCLUSIONS else current["status"]
        result = result if result in CONCLUSIONS | {"queued", "in_progress", "waiting", "pending"} else "unknown"
        evidence = f"CI {result} ([run](https://github.com/{REPO}/actions/runs/{int(current['id'])}))"
    green = next((r for r in runs if r["conclusion"] == "success"), None)
    if green is None:
        evidence += ", no green run in the latest runs"
    elif green["head_sha"] != tip:
        evidence += f", last green `{green['head_sha'][:12]}`"
    return f"{head}: {evidence}."


def _closed_pulls(start: datetime) -> list[Row]:
    """Closed PRs updated since start, whatever their number. A merge's update time is never before it."""
    pulls = []
    for page in range(1, 51):
        batch = _read(f"pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}")
        pulls += batch
        if len(batch) < 100 or _time(batch[-1]["updated_at"]) < start:
            return pulls
    raise ValueError("Closed PRs in the last hour exceed the scan window.")


def movement(rows: dict[int, Row], pulls: Sequence[Row], runs: list[Row], tip: str, cutoff: datetime) -> list[str]:
    start = cutoff - WINDOW
    cohort, _ = members(rows)
    linked = _sources(rows)

    def in_window(stamp: datetime | None) -> bool:
        return stamp is not None and start <= stamp < cutoff

    v2 = sorted(pr for pr, source in linked.items() if source in cohort)
    starts = [pr for pr in v2 if in_window(_time(rows[pr]["created_at"]))]
    v2_merges = [pr for pr in v2 if in_window(_merged_at(rows[pr]))]
    merges = {n for n, row in rows.items() if "pull_request" in row and in_window(_merged_at(row))}
    merges = sorted(merges | {int(p["number"]) for p in pulls if p["merged_at"] and in_window(_time(p["merged_at"]))})
    return [
        f"## Factory V2 flow {start:%Y-%m-%d %H:%M}–{cutoff:%H:%M} UTC",
        "",
        "- " + _main_ci(runs, tip),
        f"- V2 starts {len(starts)}: {_bounded([_pr(n) for n in starts])}",
        f"- V2 merges {len(v2_merges)}: {_bounded([_pr(n) for n in v2_merges])}",
        f"- All-repo merges {len(merges)}: {_bounded([_pr(n) for n in merges])}",
    ]


def _family(root: int, rows: dict[int, Row], parents: dict[int, int]) -> set[int]:
    family, frontier = {root}, [root]
    while frontier:
        parent = frontier.pop()
        for child, of in parents.items():
            if of == parent and child not in family:
                family.add(child)
                frontier.append(child)
    return family


def _delivered(number: int, rows: dict[int, Row], linked: dict[int, int]) -> bool:
    row = rows.get(number)
    if row is None:
        return False
    if "pull_request" in row:
        return _merged_at(row) is not None
    return row["state"] == "closed" and any(
        source == number and _merged_at(rows[pr]) for pr, source in linked.items()
    )


def _ancestors(number: int, parents: dict[int, int]) -> set[int]:
    found = set()
    while number in parents and parents[number] not in found:
        number = parents[number]
        found.add(number)
    return found


def _complete(number: int, rows: dict[int, Row], linked: dict[int, int], parents: dict[int, int]) -> bool:
    """Whether every leaf of the number's split family is delivered."""
    family = _family(number, rows, parents)
    return number in rows and all(_delivered(n, rows, linked) for n in family if n not in parents.values())


def routing(rows: dict[int, Row], now: datetime) -> tuple[list[Item], list[str]]:
    linked = _sources(rows)
    parents = {}
    for number, row in rows.items():
        if "pull_request" not in row:
            parent = split_parent(row.get("body") or "")
            if parent is not None:
                parents[number] = parent
    items, depends, open_prs = [], {}, {}
    for root in ROUTING:
        item = Item(root)
        items.append(item)
        if root not in rows:
            item.notes.append(f"#{root} not in scan")
            continue
        family = _family(root, rows, parents)
        leaves = sorted(n for n in family if n not in parents.values())
        prs = sorted(pr for pr, source in linked.items() if source in family)
        item.prs = [pr for pr in prs if rows[pr]["state"] == "open"]
        open_prs[root] = item.prs
        for number in sorted(family):
            row = rows[number]
            delivered = _delivered(number, rows, linked)
            merged_pr = any(linked.get(pr) == number and _merged_at(rows[pr]) for pr in prs)
            if row["state"] == "closed" and not delivered and number in leaves:
                item.notes.append(f"#{number} closed without a merged PR")
            elif row["state"] == "open" and merged_pr:
                item.notes.append(f"#{number} reopened after a merged PR")
            if row["state"] == "open" and number in leaves:
                refs = parse_gate_lines(row.get("body") or "", REPO).blocked_by
                for ref in sorted(refs, key=lambda r: r.sort_key()):
                    if not (ref.tracker == "github" and ref.repo == REPO.lower() and re.fullmatch(r"[0-9]{1,9}", ref.key)):
                        if "an external dependency" not in item.waits:
                            item.waits.append("an external dependency")
                            item.notes.append(f"#{root} external dependency not checked")
                        continue
                    dependency = int(ref.key)
                    if dependency not in rows:
                        item.waits.append(f"#{dependency} (not in scan)")
                        item.notes.append(f"#{root} dependency #{dependency} not in scan")
                    elif _complete(dependency, rows, linked, parents):
                        continue
                    else:
                        item.waits.append(f"#{dependency}")
                    depends.setdefault(root, set()).add(dependency)
        if family - set(leaves) and rows[root]["state"] == "closed" and not all(
            _delivered(n, rows, linked) for n in leaves
        ):
            item.notes.append(f"split parent #{root} closed before its parts were delivered")
        labels = set().union(*(_names(rows[n]) for n in [*family, *item.prs]))
        open_leaves = [n for n in leaves if rows[n]["state"] == "open"]
        if all(_delivered(n, rows, linked) for n in leaves):
            item.status = "merged"
        elif labels & OWNER_STATES:
            item.status = "owner decision"
        elif item.prs:
            item.status = "active"
        elif item.waits:
            item.status = "dependency wait"
        elif open_leaves:
            item.status = "queued"
        else:
            item.status = "incomplete"
    stale = []
    for item in items:
        for pr in open_prs.get(item.root, []):
            quiet = now - _time(rows[pr]["updated_at"])
            if quiet <= STALE:
                continue
            holder = {pr, linked[pr], *_ancestors(linked[pr], parents)}
            held = sorted(other for other, refs in depends.items() if refs & holder and other != item.root)
            holds = _bounded([f"#{n}" for n in held]) if held else "no routing work"
            stale.append(f"{_pr(pr)} for #{item.root} quiet {int(quiet / timedelta(hours=1))}h, holds {holds}")
    return items, stale


def report(
    rows: dict[int, Row],
    runs: list[Row],
    tip: str,
    cutoff: datetime,
    pulls: Sequence[Row] = (),
    *,
    now: datetime | None = None,
) -> str:
    items, stale = routing(rows, now or cutoff)
    lines = movement(rows, pulls, runs, tip, cutoff)
    lines += ["", f"### Routing work ({len(items)} items)", ""]
    for status in STATUSES:
        group = [i for i in items if i.status == status]
        if not group:
            continue
        entries = []
        for item in group:
            detail = ""
            if status == "active":
                detail = " " + " ".join(_pr(n) for n in item.prs[:3])
            elif status == "dependency wait":
                detail = " on " + " ".join(item.waits[:3])
            entries.append(f"#{item.root}{detail}")
        lines.append(f"- {status.capitalize()} {len(group)}: {_bounded(entries)}")
    lines += ["", "### Stale handoffs over two hours", ""]
    lines += [f"- {entry}" for entry in stale[:LIMIT]] or ["- none"]
    if len(stale) > LIMIT:
        lines.append(f"- +{len(stale) - LIMIT} more")
    merged = sum(i.status == "merged" for i in items)
    gaps = [note for item in items for note in item.notes]
    lines += [
        "",
        "### Verification coverage",
        "",
        f"- Pilot outcomes unverified for all {merged} merged routing items. "
        "Merged PRs and green CI show code landed, not that a routing pilot succeeded.",
        f"- Unknown or incomplete {len(gaps)}: {_bounded(gaps)}",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    if len(sys.argv) > 1:
        cutoff = now = datetime.fromisoformat(sys.argv[1]).astimezone(timezone.utc)
    else:
        now = datetime.now(timezone.utc)
        cutoff = now.replace(minute=0, second=0, microsecond=0)
    rows = _recent()
    tip = _read("commits/main")["sha"]
    runs = _read("actions/workflows/main.yml/runs?branch=main&per_page=100")["workflow_runs"]
    print(report(rows, runs, tip, cutoff, _closed_pulls(cutoff - WINDOW), now=now), end="")


if __name__ == "__main__":
    main()
