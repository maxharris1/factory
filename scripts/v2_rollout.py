"""Read GitHub metadata for the temporary Factory V2 rollout. No tracker writes."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REPO = "maxharris1/factory"
CARRY = {4972, 4973, 4974, 4975}
START = 4862
LAST_ORIGINAL = 4971
INTERVAL = timedelta(hours=2)
GRACE = timedelta(minutes=30)
PENDING_STATUSES = frozenset({"queued", "waiting", "pending"})
AUDIT_RUNS_PATH = "actions/workflows/v2-rollout.yml/runs?per_page=100"
Row = dict[str, Any]


@dataclass(frozen=True)
class Delivery:
    gap: str | None
    scan: bool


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


def _same_id(left: Any, right: Any) -> bool:
    return left is not None and right is not None and str(left) == str(right)


def _is_earlier(row: Row, created: datetime, self_created: datetime, self_id: int | str | None) -> bool:
    if created != self_created:
        return created < self_created
    row_id = row.get("id")
    if row_id is None or self_id is None:
        return False
    try:
        return int(row_id) < int(self_id)
    except (TypeError, ValueError):
        return False


def delivery(
    history: list[Row],
    now: datetime,
    self_id: int | str | None = None,
    *,
    event: str | None = None,
) -> Delivery:
    self_row = next((r for r in history if _same_id(r.get("id"), self_id)), None)
    self_event = event if event is not None else (self_row.get("event", "push") if self_row else "push")
    self_created = _time(self_row["created_at"]) if self_row and self_row.get("created_at") else now

    window = INTERVAL + GRACE
    receipts = sorted(
        (_time(r["created_at"]) for r in history if r.get("event") == "schedule" and r.get("created_at")),
        reverse=True,
    )
    if not receipts:
        gap: str | None = "Scheduled audit missing: no scheduled receipt in the latest 100 runs."
        healthy_at_last_receipt = False
    elif now - receipts[0] > window:
        missed = max(1, int((now - receipts[0]) // INTERVAL))
        unit = "slot" if missed == 1 else "slots"
        gap = f"Scheduled audit missing: last receipt {receipts[0]:%Y-%m-%d %H:%M UTC}, ~{missed} {unit} missed."
        healthy_at_last_receipt = len(receipts) >= 2 and receipts[0] - receipts[1] <= window
    elif len(receipts) < 2:
        gap = (
            f"Scheduled audit recovering: last receipt {receipts[0]:%Y-%m-%d %H:%M UTC}; "
            "awaiting a second consecutive scheduled receipt."
        )
        healthy_at_last_receipt = False
    elif receipts[0] - receipts[1] > window:
        gap = (
            f"Scheduled audit recovering: last receipt {receipts[0]:%Y-%m-%d %H:%M UTC} "
            f"followed a gap since {receipts[1]:%Y-%m-%d %H:%M UTC}; "
            "awaiting a second consecutive scheduled receipt."
        )
        healthy_at_last_receipt = False
    else:
        gap = None
        healthy_at_last_receipt = True

    if self_event != "push":
        return Delivery(gap=gap, scan=True)
    if gap is None:
        return Delivery(gap=None, scan=False)

    if not receipts:
        floor: datetime | None = None
    elif healthy_at_last_receipt:
        floor = receipts[0] + window
    else:
        floor = receipts[0]

    prior_pushes = sorted(
        t
        for r in history
        if r.get("event") == "push"
        and not _same_id(r.get("id"), self_id)
        and r.get("conclusion") != "cancelled"
        and r.get("status") not in PENDING_STATUSES
        and r.get("created_at")
        and _is_earlier(r, (t := _time(r["created_at"])), self_created, self_id)
        and (floor is None or t > floor)
    )
    last_scan: datetime | None = None
    for created in prior_pushes:
        if last_scan is None or created - last_scan >= INTERVAL:
            last_scan = created
    scan = last_scan is None or self_created - last_scan >= INTERVAL
    return Delivery(gap=gap, scan=scan)


def assess(rows: dict[int, Row], runs: list[Row], tip: str, now: datetime) -> tuple[list[str], list[str]]:
    from lib.followups import split_parent
    from lib.pr_title import github_source

    alerts = []
    originals = set(range(START, LAST_ORIGINAL + 1))
    cohort = originals | CARRY
    absent = cohort.difference(rows)
    if absent:
        alerts.append(f"Missing {len(absent)} original or carried records. Check scan coverage.")
    cohort.intersection_update(rows)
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


def _write_output(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(f"{key}={value}\n")


def decide(now: datetime | None = None) -> int:
    event = os.environ.get("GITHUB_EVENT_NAME") or "push"
    if event != "push":
        _write_output("scan", "true")
        print("scan=true")
        return 0
    now = now or datetime.now(timezone.utc)
    history = _read(AUDIT_RUNS_PATH)["workflow_runs"]
    result = delivery(history, now, os.environ.get("GITHUB_RUN_ID") or None, event=event)
    value = "true" if result.scan else "false"
    _write_output("scan", value)
    print(f"scan={value}")
    return 0


def report(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    history = _read(AUDIT_RUNS_PATH)["workflow_runs"]
    event = os.environ.get("GITHUB_EVENT_NAME") or None
    run_id = os.environ.get("GITHUB_RUN_ID") or None
    result = delivery(history, now, run_id, event=event)
    rows = _recent()
    tip = _read("commits/main")["sha"]
    runs = _read("actions/workflows/main.yml/runs?branch=main&per_page=100")["workflow_runs"]
    facts, alerts = assess(rows, runs, tip, now)
    all_alerts = ([result.gap] if result.gap else []) + alerts

    print(f"## Factory V2 at {now:%Y-%m-%d %H:%M UTC}\n")
    if run_id:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        repo = os.environ.get("GITHUB_REPOSITORY", REPO)
        print(f"Run: {server}/{repo}/actions/runs/{run_id}\n")
    for fact in facts:
        print("- " + fact)
    print("\n### Inspect\n")
    for alert in all_alerts or ["No exceptions in these checks."]:
        print("- " + alert)
    print(f"\nReport completed with {len(all_alerts)} exceptions.")
    _write_output("exceptions", str(len(all_alerts)))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else "report"
    if len(args) > 1 or command not in {"decide", "report"}:
        print("usage: v2_rollout.py [decide|report]", file=sys.stderr)
        return 2
    if command == "decide":
        return decide()
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
