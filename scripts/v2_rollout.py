"""Read GitHub metadata for the temporary Factory V2 rollout. No tracker writes."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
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
INTERVAL = timedelta(hours=1)
GRACE = timedelta(minutes=30)
FALLBACK_EPOCH = datetime(1970, 1, 1, 0, 17, tzinfo=timezone.utc) + GRACE
BURST_COOLDOWN = timedelta(minutes=45)
STALE_PR = timedelta(hours=2)
PENDING_STATUSES = frozenset({"queued", "waiting", "pending"})
PAGE_SIZE = 100
MAX_HISTORY_PAGES = 5
AUDIT_RUNS_PATH = f"actions/workflows/v2-rollout.yml/runs?per_page={PAGE_SIZE}"
DECIDE_STEP = "Decide whether to run fallback scan"
REPORT_STEP = "Report queue and main integration exceptions"
FLAG_STEP = "Flag report exceptions"
WORKFLOW_PATH = ".github/workflows/v2-rollout.yml"
JOB_NAME = "inspect"
MAX_RECEIPT_PROBES = 3
# A cache key is only a pointer to a push report; each is verified against the
# run's own attempt and job steps before it counts.
RECEIPT_KEY_PREFIX = "v2-rollout-report-v1-"
RECEIPT_KEY_RE = re.compile(r"^v2-rollout-report-v1-([0-9]+)-([0-9]+)$")
RECEIPT_CACHES_PATH = (
    f"actions/caches?ref=refs/heads/main&key={RECEIPT_KEY_PREFIX}&sort=created_at&direction=desc&per_page=10"
)
MAX_CACHE_RECEIPT_PROBES = 4
RECEIPT_ORDER_SKEW = timedelta(seconds=60)
# Per push decision, independent of burst size: one cache listing, up to two
# reads (attempt, jobs) per cached pointer, then the replay's blocker probes.
MAX_RECEIPT_READS = 1 + 2 * MAX_CACHE_RECEIPT_PROBES + MAX_RECEIPT_PROBES
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
Row = dict[str, Any]


@dataclass(frozen=True)
class Delivery:
    gap: str | None
    scan: bool
    blockers: tuple[Row, ...] = ()
    uncertainty: str | None = None
    priority: tuple[Row, ...] = ()
    contested: bool = False


@dataclass(frozen=True)
class Receipt:
    run_id: int
    attempt: int
    event: str
    created: datetime
    exceptions: bool


@dataclass(frozen=True)
class Lookup:
    receipt: Receipt | None
    uncertainty: str | None
    reads: int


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


def _audit_history(history: list[Row] | None = None) -> tuple[list[Row], bool]:
    history = [] if history is None else history
    complete = False
    for page in range(len(history) // PAGE_SIZE + 1, MAX_HISTORY_PAGES + 1):
        path = AUDIT_RUNS_PATH if page == 1 else f"{AUDIT_RUNS_PATH}&page={page}"
        batch = _read(path)["workflow_runs"]
        history.extend(batch)
        if len(batch) < PAGE_SIZE:
            complete = True
            break
        if sum(r["event"] == "schedule" for r in history) >= 2:
            break
        if _time(history[0]["created_at"]) - _time(history[-1]["created_at"]) >= timedelta(hours=4):
            break
    return history, complete


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _run_bound(run: Any) -> bool:
    if not isinstance(run, dict):
        return False
    repo = run.get("repository")
    if not isinstance(repo, dict) or repo.get("full_name") != REPO:
        return False
    if run.get("path") != WORKFLOW_PATH or run.get("head_branch") != "main":
        return False
    run_id = run.get("id")
    attempt = run.get("run_attempt")
    return _is_int(run_id) and _is_int(attempt) and attempt >= 1


def _bound_job(run: Any, jobs: Any) -> Row | None:
    if not _run_bound(run) or not isinstance(jobs, dict):
        return None
    items = jobs.get("jobs")
    if not isinstance(items, list):
        return None
    matching = [j for j in items if isinstance(j, dict) and j.get("name") == JOB_NAME]
    if len(matching) != 1:
        return None
    job = matching[0]
    if not _is_int(job.get("run_id")) or job["run_id"] != run["id"]:
        return None
    if not _is_int(job.get("run_attempt")) or job["run_attempt"] != run["run_attempt"]:
        return None
    if not isinstance(job.get("steps"), list):
        return None
    return job


def outcome(run: Row, jobs: Row) -> str:
    job = _bound_job(run, jobs)
    if job is None:
        return "unbound"
    if job.get("status") != "completed":
        return "pending"

    raw_steps = job["steps"]
    if not all(isinstance(s, dict) for s in raw_steps):
        return "unbound"
    steps = (
        sorted(raw_steps, key=lambda s: s["number"])
        if all(_is_int(s.get("number")) for s in raw_steps)
        else raw_steps
    )
    report_indices = [i for i, s in enumerate(steps) if s.get("name") == REPORT_STEP]
    if len(report_indices) != 1:
        if not steps and job.get("conclusion") == "cancelled":
            return "cancelled"
        return "unbound"

    report_idx = report_indices[0]
    report_step = steps[report_idx]
    if report_step.get("status") != "completed":
        return "pending"

    conclusion = report_step.get("conclusion")
    if conclusion == "success":
        return "completed"
    if conclusion in FAILED_CONCLUSIONS:
        return "report_failed"
    if conclusion == "cancelled":
        return "cancelled"

    earlier = steps[:report_idx]
    if (
        job.get("conclusion") == "cancelled"
        or run.get("conclusion") == "cancelled"
        or any(s.get("conclusion") == "cancelled" for s in earlier)
    ):
        return "cancelled"
    if any(s.get("conclusion") in FAILED_CONCLUSIONS for s in earlier):
        return "setup_failed"
    if conclusion == "skipped":
        decide_step = next((s for s in earlier if s.get("name") == DECIDE_STEP), None)
        if (
            decide_step is not None
            and decide_step.get("status") == "completed"
            and decide_step.get("conclusion") == "success"
        ):
            return "skipped"
        if job.get("conclusion") in FAILED_CONCLUSIONS:
            return "setup_failed"
    return "unbound"


def _exceptions_flagged(job: Row) -> bool:
    flag = next((s for s in job["steps"] if isinstance(s, dict) and s.get("name") == FLAG_STEP), None)
    return bool(flag is not None and flag.get("conclusion") == "failure")


def _probe(row: Row) -> tuple[str, Receipt | None]:
    if not _run_bound(row):
        return "unbound", None
    run_id, attempt = row["id"], row["run_attempt"]
    try:
        payload = _read(f"actions/runs/{run_id}/attempts/{attempt}/jobs")
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            return "unreadable", None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError):
        return "unreadable", None
    result = outcome(row, payload)
    if result != "completed":
        return result, None
    job = _bound_job(row, payload)
    assert job is not None
    return result, Receipt(run_id, attempt, row["event"], _time(row["created_at"]), _exceptions_flagged(job))


def _prior_pushes(
    history: list[Row], self_created: datetime, self_id: int | str | None
) -> list[tuple[datetime, Row]]:
    by_id: dict[int, tuple[datetime, Row]] = {}
    for row in history:
        if row.get("event") != "push":
            continue
        if _same_id(row.get("id"), self_id) or not row.get("created_at"):
            continue
        try:
            created = _time(row["created_at"])
        except (TypeError, ValueError):
            continue
        if not _is_earlier(row, created, self_created, self_id):
            continue
        row_id = row.get("id")
        if not _is_int(row_id):
            continue
        existing = by_id.get(row_id)
        if existing is None:
            by_id[row_id] = (created, row)
        else:
            old_attempt = existing[1].get("run_attempt") if _is_int(existing[1].get("run_attempt")) else 0
            new_attempt = row.get("run_attempt") if _is_int(row.get("run_attempt")) else 0
            if new_attempt > old_attempt:
                by_id[row_id] = (created, row)

    return sorted(by_id.values(), key=lambda pair: (pair[0], pair[1]["id"]))


def latest_receipt(
    history: list[Row],
    self_created: datetime,
    self_id: int | str | None,
    *,
    complete: bool,
) -> Lookup:
    candidates = _prior_pushes(history, self_created, self_id)
    reads = 0
    uncertainty: str | None = None
    exhausted = False

    for _, row in reversed(candidates):
        run_id = row["id"]
        if not _run_bound(row):
            if uncertainty is None:
                uncertainty = f"newer push {run_id} unbound; latest receipt may be newer"
            continue
        if reads >= MAX_RECEIPT_PROBES:
            exhausted = True
            break
        reads += 1
        result, receipt = _probe(row)
        if receipt is not None:
            return Lookup(receipt=receipt, uncertainty=uncertainty, reads=reads)
        if result in {"unbound", "unreadable"} and uncertainty is None:
            uncertainty = f"newer push {run_id} {result}; latest receipt may be newer"

    if uncertainty is None:
        if exhausted:
            uncertainty = f"no verified report in the {MAX_RECEIPT_PROBES} newest pushes"
        elif not complete:
            uncertainty = "predecessor may be outside the visible runs"
    return Lookup(receipt=None, uncertainty=uncertainty, reads=reads)


def _parse_receipt_key(entry: Any) -> tuple[int, int] | None:
    if not isinstance(entry, dict) or entry.get("ref") != "refs/heads/main":
        return None
    match = RECEIPT_KEY_RE.match(str(entry.get("key", "")))
    if match is None:
        return None
    run_id, attempt = int(match[1]), int(match[2])
    return (run_id, attempt) if run_id > 0 and attempt > 0 else None


def _cached_receipt(
    history: list[Row], self_created: datetime, self_id: int | str | None
) -> tuple[Lookup, dict[int, str]]:
    try:
        payload = _read(RECEIPT_CACHES_PATH)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return Lookup(None, "receipt cache unreadable", 1), {}
    entries = payload.get("actions_caches") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return Lookup(None, "receipt cache unreadable", 1), {}

    rows = {(r.get("id"), r.get("run_attempt")): r for r in history if isinstance(r, dict)}
    reads, probes = 1, 0
    best: Receipt | None = None
    uncertainty: str | None = None
    probed: dict[int, str] = {}
    seen: set[tuple[int, int]] = set()

    def doubt(reason: str) -> None:
        nonlocal uncertainty
        if best is None and uncertainty is None:
            uncertainty = reason

    for entry in entries:
        pointer = _parse_receipt_key(entry)
        try:
            saved = _time(entry["created_at"])
        except (TypeError, KeyError, ValueError):
            saved = None
        if best is not None and saved is not None and saved < best.created - RECEIPT_ORDER_SKEW:
            break
        if pointer is None or saved is None:
            doubt("receipt cache entry malformed")
            continue
        if pointer in seen or _same_id(pointer[0], self_id):
            continue
        seen.add(pointer)
        if probes >= MAX_CACHE_RECEIPT_PROBES:
            doubt(f"no verified receipt in the {MAX_CACHE_RECEIPT_PROBES} newest cache entries")
            break
        probes += 1
        run_id, attempt = pointer
        row = rows.get(pointer)
        in_history = row is not None
        if row is None:
            reads += 1
            try:
                row = _read(f"actions/runs/{run_id}/attempts/{attempt}")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
                doubt(f"cached receipt {run_id}/{attempt} unreadable")
                continue
        try:
            created = _time(row["created_at"])
        except (TypeError, KeyError, ValueError):
            created = None
        if not (
            _run_bound(row)
            and row["id"] == run_id
            and row["run_attempt"] == attempt
            and row.get("event") == "push"
            and created is not None
            and _is_earlier(row, created, self_created, self_id)
        ):
            doubt(f"cached receipt {run_id}/{attempt} unbound")
            continue
        reads += 1
        status, receipt = _probe(row)
        if in_history:
            probed[run_id] = status
        if receipt is None:
            doubt(f"cached receipt {run_id}/{attempt} {status}")
        elif best is None or (receipt.created, receipt.run_id) > (best.created, best.run_id):
            best = receipt
    return Lookup(best, uncertainty, reads), probed


def _closed_pulls(start: datetime) -> list[Row]:
    pulls = []
    for page in range(1, 51):
        batch = _read(f"pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}")
        pulls.extend(batch)
        if len(batch) < 100 or _time(batch[-1]["updated_at"]) < start:
            return pulls
    raise ValueError("Closed PRs in the last hour exceed the scan window.")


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


def _slot(created: datetime) -> int:
    return (created - FALLBACK_EPOCH) // INTERVAL


def _fallback_due(created: datetime, last_scan: datetime | None) -> bool:
    return last_scan is None or (_slot(created) > _slot(last_scan) and created - last_scan >= BURST_COOLDOWN)


def _self_row(history: list[Row], self_id: int | str | None) -> Row | None:
    return next((r for r in history if _same_id(r.get("id"), self_id)), None)


def _self_created(history: list[Row], now: datetime, self_id: int | str | None) -> datetime:
    self_row = _self_row(history, self_id)
    return _time(self_row["created_at"]) if self_row and self_row.get("created_at") else now


def _schedule_times(history: list[Row]) -> list[datetime]:
    return sorted(
        (_time(r["created_at"]) for r in history if r.get("event") == "schedule" and r.get("created_at")),
        reverse=True,
    )


def _could_be_first(created: datetime, previous: datetime, unseen: datetime) -> bool:
    slot_start = FALLBACK_EPOCH + _slot(created) * INTERVAL
    latest_anchor = min(unseen, slot_start - datetime.resolution, created - BURST_COOLDOWN)
    return not _fallback_due(previous, latest_anchor)


def _fallback(
    gap: str,
    pushes: list[tuple[datetime, Row]],
    current: datetime,
    unseen: datetime | None,
    evidence: Mapping[int, str],
    probes: int,
    seed: tuple[datetime, Row] | None = None,
) -> Delivery:
    last_scans: deque[tuple[datetime, Row]] = deque([seed] if seed else [])
    expired: list[Row] = []
    previous: datetime | None = seed[0] if seed else None
    for created, row in [*pushes, (current, None)]:
        status = evidence.get(row["id"]) if row else None
        if status in {"cancelled", "setup_failed", "report_failed"}:
            continue
        due = previous is None or (unseen is not None and _could_be_first(created, previous, unseen))
        if unseen is not None and _fallback_due(created, unseen):
            unseen = None
        while last_scans and _fallback_due(created, last_scans[0][0]):
            _, candidate = last_scans.popleft()
            if row is None:
                expired.append(candidate)
            due = True
        if row is None:
            break
        if status == "completed":
            last_scans.clear()
            unseen = None
            due = True
        if status == "skipped" and not last_scans and unseen is None:
            remaining = [(t, r) for t, r in pushes if evidence.get(r["id"]) != "skipped"]
            fallback = _fallback(gap, remaining, current, None, evidence, probes, seed)
            return replace(fallback, uncertainty="skipped push contradicts replay")
        if due and status != "skipped":
            last_scans.append((created, row))
        previous = created
    blockers = tuple(row for _, row in reversed(last_scans))
    remaining_probes = max(0, MAX_RECEIPT_PROBES - probes)
    if sum(r["id"] not in evidence for r in blockers) <= remaining_probes:
        return Delivery(gap, due, blockers)

    # A failed workflow can contain a successful report. Also check the first
    # candidate in this slot and the receipts that would release the cooldown.
    priority = [r for r in blockers if r.get("conclusion") in FAILED_CONCLUSIONS]
    slot_start = FALLBACK_EPOCH + _slot(current) * INTERVAL
    if last_scans[-1][0] >= slot_start:
        priority.append(next(r for t, r in pushes if t >= slot_start))
        # Skips among the newest pushes cannot rule out earlier coverage.
        due = False
    return Delivery(gap, due, blockers, priority=(*priority, *expired))


def delivery(
    history: list[Row],
    now: datetime,
    self_id: int | str | None = None,
    *,
    event: str | None = None,
    complete: bool = True,
    evidence: Mapping[int, str] | None = None,
    receipt: Receipt | None = None,
    probes: int | None = None,
) -> Delivery:
    self_row = _self_row(history, self_id)
    self_event = event if event is not None else (self_row.get("event", "push") if self_row else "push")
    self_created = _self_created(history, now, self_id)

    window = INTERVAL + GRACE
    receipts = _schedule_times(history)
    if not receipts:
        gap: str | None = f"Scheduled audit missing: no scheduled receipt in the latest {len(history)} runs."
    elif now - receipts[0] > window:
        missed = max(1, int((now - receipts[0]) // INTERVAL))
        unit = "slot" if missed == 1 else "slots"
        gap = f"Scheduled audit missing: last receipt {receipts[0]:%Y-%m-%d %H:%M UTC}, ~{missed} {unit} missed."
    elif len(receipts) < 2:
        gap = (
            f"Scheduled audit recovering: last receipt {receipts[0]:%Y-%m-%d %H:%M UTC}; "
            "awaiting a second consecutive scheduled receipt."
        )
    elif receipts[0] - receipts[1] > window:
        gap = (
            f"Scheduled audit recovering: last receipt {receipts[0]:%Y-%m-%d %H:%M UTC} "
            f"followed a gap since {receipts[1]:%Y-%m-%d %H:%M UTC}; "
            "awaiting a second consecutive scheduled receipt."
        )
    else:
        gap = None

    if self_event != "push":
        return Delivery(gap=gap, scan=True)
    if gap is None or (receipts and self_created - receipts[0] <= window):
        return Delivery(gap=gap, scan=False)

    floor = receipts[0] + window if receipts else None

    pushes = [
        (created, row)
        for created, row in _prior_pushes(history, self_created, self_id)
        if row.get("conclusion") != "cancelled"
        and row.get("status") not in PENDING_STATUSES
        and (floor is None or created > floor)
    ]
    unseen = None
    if pushes and not complete and floor is None:
        unseen = min(pushes[0][0], _time(history[-1]["created_at"]))
    hidden = not complete and (floor is None or _time(history[-1]["created_at"]) > floor)
    contested = hidden or any(not _fallback_due(self_created, t) for t, _ in pushes)
    evidence = dict(evidence or {})
    spent = len(evidence) if probes is None else probes
    seed = None
    if (
        receipt is not None
        and receipt.event == "push"
        and _is_earlier({"id": receipt.run_id}, receipt.created, self_created, self_id)
        and (floor is None or receipt.created > floor)
    ):
        anchor = (receipt.created, receipt.run_id)
        pushes = [(t, r) for t, r in pushes if (t, r["id"]) > anchor]
        if unseen is not None and not _fallback_due(unseen - datetime.resolution, receipt.created):
            unseen = None
        seed = (receipt.created, {"id": receipt.run_id, "event": "push", "run_attempt": receipt.attempt})
        evidence[receipt.run_id] = "completed"
    result = _fallback(gap, pushes, self_created, unseen, evidence, spent, seed)
    return replace(result, contested=contested)


def members(rows: dict[int, Row]) -> tuple[set[int], dict[int, int]]:
    """V2 cohort issue numbers present in rows, and each split child's parent."""
    from lib.followups import split_parent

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
    from lib.pr_title import github_source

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
            if age > STALE_PR:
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


def _push_scan(now: datetime, run_id: str | None) -> bool:
    history, complete = _audit_history()
    evidence: dict[int, str] = {}
    receipt: Receipt | None = None
    looked_up = False
    blocker_probes = 0
    while True:
        result = delivery(
            history,
            now,
            run_id,
            event="push",
            complete=complete,
            evidence=evidence,
            receipt=receipt,
            probes=blocker_probes,
        )
        if result.contested and not looked_up:
            looked_up = True
            lookup, probed = _cached_receipt(history, _self_created(history, now, run_id), run_id)
            evidence.update(probed)
            receipt = lookup.receipt
            if receipt is not None:
                evidence[receipt.run_id] = "completed"
                _log_receipt(receipt)
            if lookup.uncertainty:
                print(f"uncertainty={lookup.uncertainty}", file=sys.stderr)
            continue
        candidates = result.priority + result.blockers
        candidate = next((row for row in candidates if row["id"] not in evidence), None)
        more_pages = not complete and len(history) < PAGE_SIZE * MAX_HISTORY_PAGES
        probes_done = candidate is None or blocker_probes == MAX_RECEIPT_PROBES
        unresolved = result.scan and bool(result.blockers) and probes_done
        if more_pages and (result.uncertainty or unresolved):
            history, complete = _audit_history(history)
            continue
        if result.uncertainty:
            print(f"uncertainty={result.uncertainty}", file=sys.stderr)
        if probes_done:
            if candidate is not None:
                print(f"uncertainty=unverified push {candidate['id']}", file=sys.stderr)
            return result.scan
        status, found = _probe(candidate)
        blocker_probes += 1
        evidence[candidate["id"]] = status
        if found is not None:
            _log_receipt(found)
            if candidate in result.blockers:
                return False
        if status in {"unreadable", "unbound", "pending"}:
            print(f"uncertainty=push {candidate['id']} {status}", file=sys.stderr)


def _log_receipt(receipt: Receipt) -> None:
    ts = receipt.created.isoformat().replace("+00:00", "Z")
    exc = "true" if receipt.exceptions else "false"
    print(f"receipt={receipt.run_id}/{receipt.attempt} created={ts} exceptions={exc}", file=sys.stderr)


def decide(now: datetime | None = None) -> int:
    event = os.environ.get("GITHUB_EVENT_NAME") or "push"
    if event != "push":
        _write_output("scan", "true")
        print("scan=true")
        return 0
    now = now or datetime.now(timezone.utc)
    run_id = os.environ.get("GITHUB_RUN_ID") or None
    value = "true" if _push_scan(now, run_id) else "false"
    _write_output("scan", value)
    print(f"scan={value}")
    return 0


def report(now: datetime | None = None) -> int:
    from scripts import v2_flow

    now = now or datetime.now(timezone.utc)
    history, _ = _audit_history()
    event = os.environ.get("GITHUB_EVENT_NAME") or None
    run_id = os.environ.get("GITHUB_RUN_ID") or None
    result = delivery(history, now, run_id, event=event)
    rows = _recent()
    tip = _read("commits/main")["sha"]
    runs = _read("actions/workflows/main.yml/runs?branch=main&per_page=100")["workflow_runs"]
    facts, alerts = assess(rows, runs, tip, now)
    all_alerts = ([result.gap] if result.gap else []) + alerts
    cutoff = now.replace(minute=0, second=0, microsecond=0)
    pulls = _closed_pulls(cutoff - v2_flow.WINDOW)
    flow = v2_flow.report(rows, runs, tip, cutoff, pulls, now=now)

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
    print("\n" + flow, end="")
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
