"""Read GitHub metadata for the temporary Factory V2 rollout. No tracker writes."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.followups import split_parent  # noqa: E402
from lib.pr_title import github_source  # noqa: E402

REPO = "maxharris1/factory"
CARRY = {4972, 4973, 4974, 4975}
START = 4862
LAST_ORIGINAL = 4971
INTERVAL = timedelta(hours=2)
Row = dict[str, Any]


def _read(path: str) -> Any:
    raw = subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"], timeout=40)
    return json.loads(raw)


def _recent() -> dict[int, Row]:
    rows = {}
    for page in range(1, 51):
        batch = _read(f"issues?state=all&sort=created&direction=desc&per_page=100&page={page}")
        for item in batch:
            if item["number"] >= START:
                rows[item["number"]] = item
        if len(batch) < 100 or min(r["number"] for r in batch) <= START:
            return rows
    raise ValueError("Rollout has exceeded the scan window. Review or retire this temporary job.")


def _names(item: Row) -> set[str]:
    return {label["name"] for label in item["labels"]}


def _tiers(item: Row) -> set[str]:
    return {name for name in _names(item) if re.fullmatch(r"priority:p[0-3]", name)}


def _time(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def members(rows: dict[int, Row]) -> tuple[set[int], dict[int, int]]:
    """V2 cohort issue numbers present in rows, and each split child's parent."""
    cohort = (set(range(START, LAST_ORIGINAL + 1)) | CARRY).intersection(rows)
    children = {}
    for number in sorted(rows):
        item = rows[number]
        if "pull_request" in item:
            continue
        parent = split_parent(item.get("body") or "")
        if parent in cohort:
            children[number] = parent
            cohort.add(number)
        if "factory:v2" in _names(item):
            cohort.add(number)
    return cohort, children


def assess(rows: dict[int, Row], runs: list[Row], tip: str, now: datetime) -> tuple[list[str], list[str]]:
    alerts = []
    originals = set(range(START, LAST_ORIGINAL + 1))
    cohort = originals | CARRY
    absent = cohort.difference(rows)
    if absent:
        alerts.append(f"Missing {len(absent)} original or carried records. Check scan coverage.")
    cohort, children = members(rows)
    counts = [0, 0, 0, 0]
    for number in sorted(cohort):
        item = rows[number]
        if item["state"] != "open":
            continue
        tiers = _tiers(item)
        if len(tiers) != 1:
            alerts.append(f"#{number} has missing or conflicting priorities.")
        else:
            counts[int(next(iter(tiers))[-1])] += 1
        if number in children and tiers != _tiers(rows[children[number]]):
            alerts.append(f"Check priority override on child #{number} of #{children[number]}.")
        if number not in CARRY and "factory:v2" not in _names(item):
            alerts.append(f"#{number} missing cohort label.")
        if "factory:ready" not in _names(item):
            alerts.append(f"Check missing intake signal or intentional hold on #{number}.")

    merged = active = 0
    for number, item in rows.items():
        if "pull_request" not in item:
            continue
        source = github_source(item, REPO, str(number))
        if not source or int(source[1:]) not in cohort:
            continue
        if item["pull_request"].get("merged_at"):
            merged += 1
        elif item["state"] == "open":
            active += 1
            age = now - _time(item["updated_at"])
            if age > INTERVAL:
                alerts.append(f"PR #{number} quiet for over two hours. Inspect job status.")
            elif age > timedelta(minutes=15) and not any(s.startswith("orch:state/") for s in _names(item)):
                alerts.append(f"PR #{number} has no visible workflow state after 15 minutes.")
    latest = next((r for r in runs if r["conclusion"] == "success"), None)
    streak = 0
    for run in runs:
        if run["conclusion"] == "cancelled":
            streak += 1
        elif run["conclusion"] is not None:
            break
    if not latest:
        alerts.append("No green main checkpoint in the latest 100 runs.")
    elif latest["head_sha"] != tip and now - _time(latest["updated_at"]) > timedelta(hours=1):
        alerts.append("Main differs from the last green head and its verification is over an hour old.")
    for run in runs:
        if run["status"] != "completed" and now - _time(run["created_at"]) > timedelta(hours=1):
            alerts.append(f"Main run {run['status']} for over an hour. Check runner capacity.")
            break
    if streak >= 3:
        alerts.append(f"{streak} cancelled main runs since the last completed non-cancelled result.")
    if any(r["head_sha"] == tip and r["conclusion"] == "failure" for r in runs[:1]):
        alerts.append("Latest main suite failed on the current revision.")
    facts = [
        f"Main {tip[:12]} | latest green {latest['head_sha'][:12] if latest else 'unknown'}",
        f"Original issues closed {sum(rows[n]['state'] == 'closed' for n in originals & rows.keys())}/110",
        f"Split children {len(children)} | merged PRs {merged} | open PRs {active}",
        "Open records by tier " + " · ".join(f"P{i} {count}" for i, count in enumerate(counts)),
        "PR counts include follow-up fixes and children. They do not measure verified product delivery.",
    ]
    return facts, alerts


def main() -> None:
    now = datetime.now(timezone.utc)
    rows = _recent()
    tip = _read("commits/main")["sha"]
    runs = _read("actions/workflows/main.yml/runs?branch=main&per_page=100")["workflow_runs"]
    facts, alerts = assess(rows, runs, tip, now)
    print(f"## Factory V2 at {now:%Y-%m-%d %H:%M UTC}\n")
    for fact in facts:
        print("- " + fact)
    print("\n### Inspect\n")
    for alert in alerts or ["No exceptions in these checks."]:
        print("- " + alert)
    if alerts:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
