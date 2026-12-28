"""A usage account's limit pauses that account, and its recipient's lane
once every account serving it is paused (#367).

When a run's stream reports the account's usage limit, telemetry records
the account as limited until the reset (lane_account_limits). Placement
(lib/device_pool.py) skips a limited account and places on another account
signed in for the harness, on the same device or another, so the harness
keeps taking jobs while any of its accounts is free. A
recipient's lane is paused (`recipient_paused`) while an older binary's
harness-wide lane_limits row holds, or while every account serving it is
limited; claim_order (lib/queue.py) claims nothing then, on every device,
because every claim reads the box's orch.db. Without the accounts serving
it (no machines.yml), any account limit pauses the lane. T6 requeues the
dead job as itself with nothing charged, MAX_SAME_LIMIT_REQUEUES times at
most for each job row while the limit stays the same: one reset time, or no
reset in the message or a reading (source `default`). Then its usual retry
rule applies. A reading can lift a hold before the printed reset, and a limit
the readings do not measure, such as one model's, then stops the job again.

A provider that is down or shedding load is no usage limit. A run that ends
on one pauses its account for a few minutes (source `outage:<n>`), longer
each time the next hold follows within an hour, and usage readings never
move that pause. T6 returns each job row free MAX_OUTAGE_REQUEUES times,
then its usual retry rule applies.

A limit lifts at `until`. Storing readings (usage_readings.store) keeps
the account's evidence per window: the newest reading of that window on any
of its devices, free at its observation when it shows room, else at its own
reset. An older reading never replaces a window's newer evidence, and a
no-reading is no evidence. Once any window's evidence is newer than a limit,
`until` moves to when every window is free, so a healthy reading of one
window never clears another window still full, and one account's reading
never moves another account's limit. An older binary's lane_limits row is
the limit of its harness's default account, and its lane_limit_evidence
is part of that account's evidence, so that account's readings move it the
same way. A later limit replaces the row with its own reset.
Nothing deletes a row, so recording and reading are idempotent.

Only a fixed source label and a reset time are stored, never the message
(SPEC section 10).
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lib import epoch, harnesses, usage_readings
from lib.lane_limit_tables import (
    ACCOUNT_DDL,
    ACCOUNT_EVIDENCE_DDL,
    ACCOUNT_EVIDENCE_TABLE,
    ACCOUNT_TABLE,
    DDL as DDL,
    EVIDENCE_DDL as EVIDENCE_DDL,
    EVIDENCE_TABLE,
    TABLE,
)

DEFAULT_LIMIT_SECONDS = 3600
USAGE_LIMIT_REASON = "usage limit"
MAX_SAME_LIMIT_REQUEUES = 6
_DEFAULT_SOURCE = "default"
NO_RESET = "; no reset time given"

OUTAGE_REASON = "provider outage"
OUTAGE_HOLD_SECONDS = (300, 600, 1200, 1800)
OUTAGE_STREAK_SECONDS = 3600
MAX_OUTAGE_REQUEUES = 6
_OUTAGE_SOURCE = "outage:"
# A reset printed to the minute may just have passed when it is read.
_JUST_RESET_SECONDS = 600

_PHRASE = re.compile(
    r"(?<!not your )usage limit|(?<!thread )(?<!context )limit reached|hit your [^·\n]{0,60}?\b(?:limit|budget)\b"
    r"|quota exceeded\. check your plan|workspace is out of credits|resource_exhausted",
    re.IGNORECASE,
)
# Each CLI's own words for a provider that is down or shedding load. Matched
# at the start of its error only, so an error quoting "529" is still charged.
# claude: code.claude.com/docs/en/errors. codex: codex-rs/protocol/src/error.rs.
# cursor: its CLI's final error line for HTTP 503.
_OUTAGE = {
    "claude": re.compile(
        r"API Error: (?:Repeated )?5\d\d\b"
        r"|(?:API Error: )?(?:Server is temporarily limiting requests|Request rejected \(429\)"
        r"|\w+ is experiencing high load|Unable to connect to API|Can.t reach the API server"
        r"|Couldn.t connect through your proxy|The response stopped arriving|Part of the response never arrived"
        r"|Connection refused|Connection dropped|No internet route|Request timed out|No response from API"
        r"|(?:Connection lost|The response stalled) before a response was produced"
        r"|(?:Server error|Connection lost|Connection closed) mid-response)",
        re.IGNORECASE,
    ),
    "codex": re.compile(
        r"exceeded retry limit, last status: (?:429|5\d\d)|unexpected status 5\d\d"
        r"|Selected model is at capacity|Policy-restricted capacity is unavailable|We.re currently experiencing high demand"
        r"|stream disconnected before completion: (?!Incomplete response)"
        r"|rate limit exceeded: |Connection failed: |request timed out",
        re.IGNORECASE,
    ),
    "cursor": re.compile(r"(?:Error: )?RetriableError:\s*\[unavailable\]", re.IGNORECASE),
}
_CURSOR_RESOURCE_EXHAUSTED = re.compile(r"^RetriableError:\s*\[resource_exhausted\]", re.IGNORECASE)
_EPOCH = re.compile(r"\|(\d{10})\b")
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_TIME = r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s?(?P<half>[ap]m)\b"
_ZONE = r"(?:\s\((?P<zone>[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*)\))?"
_RESET_AT = r"(?:try again at|resets(?: at)?)\s"
# "Jan 20th, 2027 3:04 AM", "Dec 29, 3pm (America/New_York)", "Dec 29"
_RESET_DATE = re.compile(
    _RESET_AT + r"(?P<mon>" + "|".join(_MONTHS) + r")[a-z]*\.? (?P<day>\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,? (?P<year>\d{4}))?(?:,?\s(?:at )?" + _TIME + _ZONE + r")?",
    re.IGNORECASE,
)
# "3:45pm", "3:04 PM", "Mon 12:00am"
_RESET_CLOCK = re.compile(
    _RESET_AT + r"(?:(?P<weekday>" + "|".join(_WEEKDAYS) + r")[a-z]*,?\s(?:at )?)?" + _TIME + _ZONE,
    re.IGNORECASE,
)


@dataclass(frozen=True)
class UsageLimit:
    resets_at: int | None
    outage: bool = False


@dataclass(frozen=True)
class LaneLimit:
    recipient: str
    harness: str
    bot: str
    limited_at: float
    until: int
    source: str
    account: str | None = None


def detect(harness: str, event: dict, now: float, *, remote: bool = False) -> UsageLimit | None:
    """The usage limit or provider outage one parsed stream event reports, or None.

    Claude's `api_error_status` decides before its text: 5xx is an outage,
    and 429 is one unless the text names a limit of the account. remote: the
    CLI ran on another device, whose time zone this one does not know."""
    text = error_text(harness, event)
    if text is None:
        return None
    status = event.get("api_error_status") if harness == "claude" else None
    if isinstance(status, int) and 500 <= status <= 599:
        return UsageLimit(None, outage=True)
    if _is_outage(harness, text):
        # codex also reports an `error` it goes on to recover from.
        return UsageLimit(None, outage=True) if harness != "codex" or ends_turn(harness, event) else None
    if _PHRASE.search(text):
        return UsageLimit(_parse_reset(text, now, remote=remote))
    return UsageLimit(None, outage=True) if status == 429 else None


def _is_outage(harness: str, text: str) -> bool:
    pattern = _OUTAGE.get(harness)
    return pattern is not None and pattern.match(text.strip()) is not None


def ends_turn(harness: str, event: dict) -> bool:
    """Whether event ends a turn, so that an earlier turn's outage is over."""
    driver = harnesses.find(harness)
    return driver is not None and driver.event_kind(event) in ("result", "turn.completed", "turn.failed")


def detect_line(harness: str, line: str, now: float, *, remote: bool = False) -> UsageLimit | None:
    """The usage limit or provider outage one plain-text (non-JSON) CLI line reports, or None."""
    if harness != "cursor":
        return None
    stripped = line.strip()
    if _OUTAGE["cursor"].match(stripped):
        return UsageLimit(None, outage=True)
    if not _CURSOR_RESOURCE_EXHAUSTED.match(stripped):
        return None
    return UsageLimit(_parse_reset(stripped, now, remote=remote))


def error_text(harness: str, event: dict) -> str | None:
    driver = harnesses.find(harness)
    kind = None if driver is None else driver.event_kind(event)
    if harness == "codex":
        if kind == "error":
            message = event.get("message")
        elif kind == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
        else:
            return None
    elif harness == "claude":
        if kind != "result" or not event.get("is_error"):
            return None
        message = event.get("result")
    elif harness == "cursor":
        if kind == "result" and event.get("is_error"):
            message = event.get("result")
        elif kind == "error":
            message = event.get("message")
        else:
            return None
    elif harness == "gemini":
        payload = event.get("result")
        if kind != "result" or not isinstance(payload, dict) or payload.get("status") == "SUCCESS":
            return None
        message = payload.get("error")
    else:
        return None
    return message if isinstance(message, str) else None


def _parse_reset(text: str, now: float, *, remote: bool = False) -> int | None:
    stamped = _EPOCH.search(text)
    if stamped is not None:
        return usage_readings.reset_time(int(stamped.group(1)), now)
    match = _RESET_DATE.search(text) or _RESET_CLOCK.search(text)
    if match is None:
        return None
    found = match.groupdict()
    if remote and not found["zone"] and "mon" not in found:
        return None  # read in the wrong zone, it can land a day or a week late
    try:
        zone = ZoneInfo(found["zone"]) if found["zone"] else None
    except (ZoneInfoNotFoundError, ValueError):
        return None
    start = datetime.fromtimestamp(now, zone) if zone else datetime.fromtimestamp(now).astimezone()
    try:
        at = start.replace(
            hour=_hour(found["hour"], found["half"]), minute=int(found["minute"] or 0), second=0, microsecond=0
        )
        if "mon" in found:
            at = at.replace(
                year=int(found["year"] or start.year), month=_MONTHS[found["mon"].lower()], day=int(found["day"])
            )
            if not found["year"] and at.timestamp() <= now:
                at = at.replace(year=at.year + 1)
    except ValueError:
        return None
    if "mon" not in found:
        weekday = found["weekday"]
        if weekday:
            at += timedelta(days=(_WEEKDAYS.index(weekday.lower()) - at.weekday()) % 7)
        if at.timestamp() <= now - _JUST_RESET_SECONDS:
            at += timedelta(days=7 if weekday else 1)
    return usage_readings.reset_time(int(at.timestamp()), now)


def _hour(hour: str | None, half: str | None) -> int:
    if hour is None:
        return 0
    value = int(hour) % 12
    return value + 12 if half and half.lower() == "pm" else value


def until(limit: UsageLimit, readings: list[usage_readings.Reading], now: float) -> tuple[int, str]:
    """When the lane may claim again, and the fixed label of where that came from."""
    if limit.resets_at is not None and limit.resets_at > now:
        return limit.resets_at, "message"
    full = [
        r.resets_at
        for r in readings
        if r.used is not None and r.used >= 1.0 and r.resets_at is not None and r.resets_at > now
    ]
    if full:
        return max(full), "reading"
    return int(now) + DEFAULT_LIMIT_SECONDS, _DEFAULT_SOURCE


def _valid(found: list[usage_readings.Reading]) -> list[usage_readings.Reading]:
    checked = (usage_readings.from_row(r.window, r.used, r.resets_at, r.observed_at) for r in found)
    return [r for r in checked if r is not None]


def readings(connection: sqlite3.Connection, account: str) -> list[usage_readings.Reading]:
    found = (row.reading() for row in usage_readings.stored(connection, account) or [])
    return [r for r in found if r is not None]


def record(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    harness: str,
    bot: str,
    account: str,
    limit: UsageLimit,
    now: float,
) -> LaneLimit | None:
    """Mark account limited in the caller's transaction, keeping the later
    `until` while an earlier limit still holds. An outage reported during
    an earlier outage's hold joins that hold. None when the job row is
    missing."""
    job = connection.execute("SELECT recipient FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        return None
    connection.execute(ACCOUNT_DDL)
    held = account_limits(connection, now).get(account)
    if limit.outage:
        if held is not None and held.source.startswith(_OUTAGE_SOURCE):
            return held
        reset, source = _outage_until(connection, account, now)
    else:
        reset, source = until(limit, readings(connection, account), now)
    if held is not None and held.until > reset:
        reset = held.until
        if not held.source.startswith(_OUTAGE_SOURCE):
            source = held.source
    connection.execute(
        f"""
        INSERT OR REPLACE INTO {ACCOUNT_TABLE}
            (account, harness, bot, recipient, limited_at, until, source, job_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (account, harness, bot, str(job[0]), now, reset, source, job_id),
    )
    return account_limits(connection, now).get(account)


def _outage_until(connection: sqlite3.Connection, account: str, now: float) -> tuple[int, str]:
    """The end and source of account's next outage hold, a step longer than
    its last one when that ended less than OUTAGE_STREAK_SECONDS ago."""
    row = connection.execute(
        f"SELECT source, until FROM {ACCOUNT_TABLE} WHERE account = ? AND source LIKE '{_OUTAGE_SOURCE}%'",
        (account,),
    ).fetchone()
    streak = 0
    if row is not None and now < float(row[1]) + OUTAGE_STREAK_SECONDS:
        streak = int(str(row[0]).removeprefix(_OUTAGE_SOURCE))
    hold = OUTAGE_HOLD_SECONDS[min(streak, len(OUTAGE_HOLD_SECONDS) - 1)]
    return int(now) + hold, f"{_OUTAGE_SOURCE}{streak + 1}"


def reevaluate(
    connection: sqlite3.Connection,
    account: str,
    incoming: list[usage_readings.Reading],
) -> None:
    """Fold the incoming and stored readings into the account's per-window
    evidence, in the caller's transaction. A default account's evidence also
    holds an older binary's lane_limit_evidence, the newest of each window
    winning. Each limit older than that evidence moves to when every window
    is free: the account's own, and an older binary's lane_limits row when
    account is its harness's default. An outage hold stays as it is."""
    connection.execute(ACCOUNT_EVIDENCE_DDL)
    connection.executemany(
        f"""
        INSERT INTO {ACCOUNT_EVIDENCE_TABLE} (account, window, observed_at, free_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (account, window) DO UPDATE SET
            observed_at = excluded.observed_at, free_at = excluded.free_at
        WHERE excluded.observed_at > {ACCOUNT_EVIDENCE_TABLE}.observed_at
        """,
        [
            (account, r.window, r.observed_at, r.observed_at if r.used < 1.0 else r.resets_at)
            for r in [*_valid(incoming), *readings(connection, account)]
            if r.used is not None
        ],
    )
    legacy = (
        f"""UNION ALL SELECT window, observed_at, free_at FROM {EVIDENCE_TABLE}
        WHERE {usage_readings.DEFAULT_ACCOUNT_SQL} = :account"""
        if _has_table(connection, EVIDENCE_TABLE)
        else ""
    )
    evidence: dict[str, tuple[float, float]] = {}
    for window, observed_at, free_at in connection.execute(
        f"""
        SELECT window, observed_at, free_at FROM {ACCOUNT_EVIDENCE_TABLE} WHERE account = :account
        {legacy}
        """,
        {"account": account},
    ):
        evidence[window] = max(evidence.get(window, (observed_at, free_at)), (observed_at, free_at))
    if not evidence:
        return
    newest = max(observed for observed, _ in evidence.values())
    free = max(free_at for _, free_at in evidence.values())
    all_free = free <= newest
    until_sql = "MIN(until, ?)" if all_free else "?"
    for table, owner in ((ACCOUNT_TABLE, "account"), (TABLE, usage_readings.DEFAULT_ACCOUNT_SQL)):
        if _has_table(connection, table):
            connection.execute(
                f"UPDATE {table} SET until = {until_sql} WHERE {owner} = ? AND limited_at < ? "
                f"AND source NOT LIKE '{_OUTAGE_SOURCE}%'",
                (math.ceil(free), account, newest),
            )


def active(connection: sqlite3.Connection, recipient: str, now: float) -> LaneLimit | None:
    """recipient's lane limit while it holds, or None."""
    if not _has_table(connection, TABLE):
        return None
    row = connection.execute(
        f"SELECT recipient, harness, bot, limited_at, until, source, NULL FROM {TABLE} WHERE recipient = ?",
        (recipient,),
    ).fetchone()
    return None if row is None else _holding(row, now)


def all_active(connection: sqlite3.Connection, now: float) -> list[LaneLimit]:
    if not _has_table(connection, TABLE):
        return []
    rows = connection.execute(f"SELECT recipient FROM {TABLE} ORDER BY recipient").fetchall()
    return [limit for limit in (active(connection, str(r[0]), now) for r in rows) if limit]


def account_limits(connection: sqlite3.Connection, now: float) -> dict[str, LaneLimit]:
    """Each account's lane limit while it holds, keyed by account id."""
    if not _has_table(connection, ACCOUNT_TABLE):
        return {}
    rows = connection.execute(
        f"SELECT recipient, harness, bot, limited_at, until, source, account FROM {ACCOUNT_TABLE} ORDER BY account"
    )
    return {limit.account: limit for limit in (_holding(row, now) for row in rows) if limit is not None}


def _holding(row: tuple, now: float) -> LaneLimit | None:
    until = epoch.read(row[4])
    if until <= now:
        return None
    return LaneLimit(
        str(row[0]), str(row[1]), str(row[2]), epoch.read(row[3]), int(until), str(row[5]),
        None if row[6] is None else str(row[6]),
    )


def recipient_paused(
    connection: sqlite3.Connection, recipient: str, now: float, serving: frozenset[str] | None
) -> LaneLimit | None:
    """The limit that pauses recipient's whole lane now, or None.

    An older binary's harness-wide row pauses it. So does a limit on every
    account in `serving` (the accounts on devices that take new work), until
    the first of them lifts. `serving` None means they are not known (no
    machines.yml): then any account limit for the recipient pauses its lane
    until the last one lifts. An empty `serving` pauses nothing by account."""
    legacy = active(connection, recipient, now)
    if legacy is not None:
        return legacy
    limits = account_limits(connection, now)
    if serving is None:
        held = [limit for limit in limits.values() if limit.recipient == recipient]
        return max(held, key=lambda limit: limit.until, default=None)
    if serving and serving <= limits.keys():
        return min((limits[account] for account in serving), key=lambda limit: limit.until)
    return None


def paused_through(
    connection: sqlite3.Connection, now: float, serving: Mapping[str, frozenset[str]]
) -> dict[str, float]:
    """Time up to each recipient's value is lane-limit waiting, never lag:
    the end, at most now, of its latest whole-lane pause, as
    `recipient_paused` decides it. A recipient missing from `serving` has
    its serving accounts unknown."""
    through: dict[str, float] = {}
    if _has_table(connection, TABLE):
        for recipient, until in connection.execute(f"SELECT recipient, until FROM {TABLE}"):
            through[str(recipient)] = min(float(until), now)
    if not _has_table(connection, ACCOUNT_TABLE):
        return through
    spans = {
        str(account): (str(recipient), float(limited_at), float(until))
        for account, recipient, limited_at, until in connection.execute(
            f"SELECT account, recipient, limited_at, until FROM {ACCOUNT_TABLE}"
        )
    }
    for recipient in {span[0] for span in spans.values()} | serving.keys():
        accounts = serving.get(recipient)
        if accounts is None:
            ends = [until for owner, _, until in spans.values() if owner == recipient]
        elif accounts and accounts <= spans.keys():
            start = max(spans[account][1] for account in accounts)
            end = min(spans[account][2] for account in accounts)
            ends = [end] if start < end else []
        else:
            ends = []
        if ends:
            through[recipient] = max(through.get(recipient, 0.0), min(max(ends), now))
    return through


def label(limit: LaneLimit) -> str:
    """`usage limit until <time>` or `provider outage until <time>`, in the box's local time."""
    at = datetime.fromtimestamp(limit.until).astimezone()
    reason = OUTAGE_REASON if limit.source.startswith(_OUTAGE_SOURCE) else USAGE_LIMIT_REASON
    return f"{reason} until {at.strftime('%Y-%m-%d %H:%M %Z')}"


def event_detail(limit: LaneLimit) -> str:
    """The label for a job's event, with NO_RESET when only the default hold set the end."""
    return label(limit) + (NO_RESET if limit.source == _DEFAULT_SOURCE else "")


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )
