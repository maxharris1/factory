"""Pure Tree view ticket model: join feeder items and ticket rows into tiles.

Contract: docs/design/mission-control/tree-view/README.md ("Data").
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from lib import epoch
from lib.pr_title import CONVENTIONAL_TYPES

NEW_YORK = ZoneInfo("America/New_York")
TITLE_LIMIT = 120

_EXCLUDED_FEEDER_STATES = frozenset({"abandoned", "closed"})
_WAITING_FEEDER_STATES = frozenset({"eligible", "waiting-capacity", "waiting-blocked"})
_TICKET_TYPE_MAP = {
    "feature": "feature",
    "bug-fix": "bug fix",
    "refactoring": "refactor",
    "perf-issue": "perf",
}
_PREFIX_TYPE_MAP = {
    "feat": "feature",
    "fix": "bug fix",
    "refactor": "refactor",
    "perf": "perf",
    "docs": "docs",
}
_TITLE_PREFIX = re.compile(
    r"^(?P<kind>" + "|".join(CONVENTIONAL_TYPES) + r")(?:\([^)]+\))?!?:[ \t]*(?P<rest>\S.*)$",
    re.IGNORECASE,
)


def _row_issue(row: Mapping[str, Any]) -> str:
    source = row.get("source")
    if isinstance(source, str) and source:
        return source.removeprefix("#")
    return str(row["ticket_id"])


def _row_priority(row: Mapping[str, Any]) -> tuple[int, int, str]:
    if row.get("state") == "abandoned":
        rank = 0
    elif row.get("shipped_how"):
        rank = 2
    else:
        rank = 1
    tid = str(row.get("ticket_id") or "")
    return (rank, int(tid) if tid.isdigit() else 0, tid)


def _ny_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(NEW_YORK).date()
    seconds = epoch.cell(value)
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, tz=NEW_YORK).date()


def _parse_title_and_type(raw_title: object, ticket_type: object) -> tuple[str, str | None]:
    text = str(raw_title).strip() if raw_title is not None else ""
    prefix_kind: str | None = None
    match = _TITLE_PREFIX.match(text)
    if match is not None:
        prefix_kind = match.group("kind").lower()
        text = match.group("rest").strip()
    if len(text) > TITLE_LIMIT:
        text = text[: TITLE_LIMIT - 1] + "…"

    resolved_type: str | None = None
    if isinstance(ticket_type, str):
        resolved_type = _TICKET_TYPE_MAP.get(ticket_type.strip().lower())
    if resolved_type is None and prefix_kind is not None:
        resolved_type = _PREFIX_TYPE_MAP.get(prefix_kind)
    return text, resolved_type


def _ticket_state(
    item: Mapping[str, Any] | None, row: Mapping[str, Any] | None
) -> str | None:
    if row is not None and row.get("state") == "abandoned":
        return None
    shipped = bool(row is not None and row.get("shipped_how"))
    if item is not None and item.get("state") in _EXCLUDED_FEEDER_STATES and not shipped:
        return None
    if shipped:
        return "done"
    if (row is not None and row.get("wait")) or (
        item is not None and item.get("state") == "refused-intake"
    ):
        return "needs-you"
    if row is None and item is not None and item.get("state") in _WAITING_FEEDER_STATES:
        return "waiting"
    return "progress"


def _done_days_ago(state: str, row: Mapping[str, Any] | None, now_date: date | None) -> int | None:
    if state != "done" or row is None or now_date is None:
        return None
    shipped_date = _ny_date(row.get("shipped_at"))
    if shipped_date is None:
        return None
    return max(0, (now_date - shipped_date).days)


def _split_parent_of(item: Mapping[str, Any] | None) -> str | None:
    if item is None:
        return None
    raw = item.get("split_parent")
    if raw is None:
        return None
    cleaned = str(raw).removeprefix("#").strip()
    return cleaned or None


def tree_tickets(
    items: Iterable[Mapping[str, Any]],
    rows: Iterable[Mapping[str, Any]],
    *,
    now: float | int | datetime,
) -> list[dict[str, Any]]:
    items_by_id: dict[tuple[str, str], Mapping[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for item in items:
        join_key = (str(item["repo"]).casefold(), str(item["issue"]).removeprefix("#"))
        if join_key not in items_by_id:
            order.append(join_key)
        items_by_id[join_key] = item

    rows_by_id: dict[tuple[str, str], Mapping[str, Any]] = {}
    rows_for_id: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        join_key = (str(row["repo"]).casefold(), _row_issue(row))
        rows_for_id.setdefault(join_key, []).append(row)
        existing = rows_by_id.get(join_key)
        if existing is None:
            if join_key not in items_by_id:
                order.append(join_key)
            rows_by_id[join_key] = row
        elif _row_priority(row) >= _row_priority(existing):
            rows_by_id[join_key] = row

    now_date = _ny_date(now)
    built: list[tuple[dict[str, Any], Mapping[str, Any] | None]] = []
    by_issue: dict[tuple[str, str], str] = {}
    by_pr: dict[tuple[str, str], str] = {}
    linear_by_key: dict[str, str | None] = {}

    for join_key in order:
        item = items_by_id.get(join_key)
        row = rows_by_id.get(join_key)
        state = _ticket_state(item, row)
        if state is None:
            continue

        repo_cf, issue = join_key
        primary = row if row is not None else items_by_id[join_key]
        repo = str(primary["repo"])
        tracker = (row.get("tracker") if row is not None else None) or (
            item.get("tracker") if item is not None else None
        )
        key = f"{repo}#{issue}"
        label = issue if tracker == "linear" else f"{repo.rsplit('/', 1)[-1]}#{issue}"
        address = f"{row['repo']}#{row['ticket_id']}" if row is not None else key
        raw_title = (item.get("title") if item is not None else None) or (
            row.get("title") if row is not None else None
        )
        title, resolved_type = _parse_title_and_type(
            raw_title, item.get("ticket_type") if item is not None else None
        )

        ticket: dict[str, Any] = {
            "key": key,
            "address": address,
            "label": label,
            "title": title,
            "type": resolved_type,
            "state": state,
            "leftover": False,
            "depends_on": [],
            "done_days_ago": _done_days_ago(state, row, now_date),
            "split_parent": _split_parent_of(item),
        }
        built.append((ticket, item))
        by_issue[(repo_cf, issue)] = key

        if tracker == "linear":
            linear_by_key[issue] = None if issue in linear_by_key else key
        for tracked_row in rows_for_id.get(join_key, ()):
            if tracked_row.get("state") == "abandoned":
                continue
            pr = tracked_row.get("pr")
            if pr is not None:
                pr_text = str(pr).strip().removeprefix("#").strip()
                if pr_text:
                    by_pr.setdefault((repo_cf, pr_text), key)
            row_tracker = tracked_row.get("tracker") or tracker
            if row_tracker != "linear":
                tid_text = str(tracked_row["ticket_id"]).strip().removeprefix("#").strip()
                if tid_text:
                    by_pr.setdefault((repo_cf, tid_text), key)

    for ticket, item in built:
        if item is None:
            continue
        raw_deps = item.get("depends_on")
        if not raw_deps:
            continue
        ticket_key = ticket["key"]
        seen: set[str] = set()
        resolved: list[str] = []
        for ref in raw_deps:
            if not isinstance(ref, (list, tuple)) or len(ref) != 3:
                continue
            ref_tracker, ref_repo, ref_key = ref
            ref_repo_cf = str(ref_repo).casefold()
            norm_key = str(ref_key).strip().removeprefix("#").strip()
            target = by_issue.get((ref_repo_cf, norm_key)) or by_pr.get((ref_repo_cf, norm_key))
            if target is None and ref_tracker == "linear":
                target = linear_by_key.get(norm_key)
            if target is None or target == ticket_key or target in seen:
                continue
            seen.add(target)
            resolved.append(target)
        ticket["depends_on"] = resolved

    return [ticket for ticket, _ in built]
