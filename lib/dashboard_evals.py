"""The Monday eval reports, collected for the dashboard as evals.json.

deploy/weekly-eval.sh writes `orch eval-report --json` each week as
weekly-YYYY-MM-DD.json in the evals dir. `collect_weekly` reads the newest
KEEP of them into one bundle:

    {schema: 1, state: "ok" | "no snapshots" | "no dir", skipped,
     weeks: [{week: "YYYY-MM-DD", since, until,
              metrics: {key: number | null | "unrecorded"}}],
     weekly_digest?: object, model_scorecard?: array, release_scorecard?: object}

`week` selects a single snapshot by YYYY-MM-DD. The release scorecard
uses the newest selected report's whole-window totals for `project`
(default "all"), with the report's baseline and comparison when present.
Project-specific bundles omit global metrics, digest and model rows.
The scorecard uses only the space left after the existing sections and weeks.

Weeks are newest first. A candidate is a name starting `weekly-` with
`.json` in it. A candidate is skipped and counted in `skipped` when its name
or date is malformed, when it is not one regular, singly linked file opened
without following a link inside the dir, when it is over MAX_SNAPSHOT_BYTES,
or when it is not UTF-8 JSON (NaN and Infinity included) with an object
`metrics`. Inside a kept week only METRIC_KEYS are kept, any value but a
finite number or null, or an integer too large for a float, becomes
"unrecorded", and a `since` or `until` that is not YYYY-MM-DDTHH:MM:SSZ
becomes null. Only the newest readable report supplies the optional
weekly_digest and model_scorecard at the root. Older `qa_by_runner` rows
may omit the `partial` count. Each section must match
the producer's fields and types, and its labels are redacted. Sections
that fit alongside the newest week are kept in declaration order. Older
weeks are dropped and counted as skipped until the published JSON fits
MAX_BUNDLE_BYTES.
`evals_json` adds the snapshot's `generated_at_epoch` beside them, as tickets.json does.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from datetime import date
from pathlib import Path

SCHEMA = 1
NAME = re.compile(r"^weekly-(\d{4}-\d{2}-\d{2})\.json$", re.ASCII)
TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", re.ASCII)
KEEP = 12
MAX_SNAPSHOT_BYTES = 256 * 1024
MAX_BUNDLE_BYTES = 64 * 1024
UNRECORDED = "unrecorded"
METRIC_KEYS = (
    "tickets-succeeded",
    "first-pass-approve-rate",
    "cap-rate",
    "poll-errors",
    "stuck-jobs",
    "failed-jobs",
    "cycle-time-p50-hours",
    "cycle-time-p90-hours",
    "max-interventions",
    "wasted-wakes",
    "productive-cost-usd",
    "wasted-cost-usd",
)

CAUSE_COUNT = {"cause": "text", "count": "count"}
SHADOW_CALIBRATION = {
    "security_scans": dict.fromkeys(("total", "clean", "findings", "skipped", "failed", "critical_high"), "count"),
    "change_classifications": dict.fromkeys((
        "total", "ready", "failed", "needs_human_risk", "needs_human_decision",
        "both_held", "classifier_only", "hold_paths_only",
    ), "count"),
}
GLOBAL_ROLLUPS = {
    "weekly_digest": {
        "failure_causes": [CAUSE_COUNT],
        "conflict_files": [{"path": "text", "count": "count"}],
        "overruled_reasons": [CAUSE_COUNT],
        "decisions": {"another_round": "count", "overrule": "count", "split": "count"},
        "qa_by_runner": [{
            "runner": "text", "passed": "count", "failed": "count", "blocked": "count", "cancelled": "count",
            "partial": {"$optional": "count"},
            "lanes": "optional_number", "lane_hours": "optional_number", "queue_wait_hours": "optional_number",
        }],
        "account_totals": [{
            "account": "text", "jobs": "count", "tokens_in": "count", "tokens_cached": "count",
            "tokens_out": "count", "shadow_usd": "number",
        }],
        "shadow_calibration": {"$optional": SHADOW_CALIBRATION},
    },
    "model_scorecard": [{
        "role": "text", "harness": "text", "model": "text", "effort": "text", "jobs": "count", "tickets": "count",
        "r1_approve_pct": "nullable_number", "avg_review_rounds": "nullable_number", "fail_pct": "nullable_number",
        "median_elapsed_seconds": "nullable_number", "shadow_usd_per_ticket": "nullable_number",
        "avg_total_tokens": "optional_number", "exit0_fail_pct": "optional_number",
        "escape_pct": "optional_number",
    }],
}

SCORE_CELL = {"value": "nullable_number", "label": "text", "covered": "count", "total": "count"}
DISTRIBUTION = {**SCORE_CELL, "p50": "nullable_number", "p90": "nullable_number"}
SCORE_FIELDS = {
    **dict.fromkeys((
        "verified_delivery", "first_review_approve", "escape_rate", "escalations",
        "tokens_measured", "tokens_estimated", "cost_usd_measured", "cost_usd_estimated",
    ), SCORE_CELL),
    "rounds": DISTRIBUTION,
    "cycle_hours": DISTRIBUTION,
}
TOTAL = {"outcomes": "count", **SCORE_FIELDS}
SAMPLE = {"outcomes": "count", "settled": "count"}
COMPARISON = {
    "sample": {"current": SAMPLE, "baseline": SAMPLE},
    "delta": dict.fromkeys((*SCORE_FIELDS, "rounds_p90", "cycle_hours_p90"), "nullable_number"),
    "assessment": "text",
}
WINDOW = {"since": {"$optional": "text"}, "until": {"$optional": "text"}}
ROLLUP_SCHEMA = {
    **GLOBAL_ROLLUPS,
    "release_scorecard": {
        "project": "text", "state": "text", "version": {"$optional": "count"},
        "window": {"$optional": WINDOW}, "baseline_window": {"$optional": WINDOW},
        "current": {"$optional": TOTAL}, "baseline": {"$optional": TOTAL},
        "comparison": {"$optional": COMPARISON},
    },
}


def collect_weekly(
    evals_dir: Path, epoch: float | None = None, *, project: str = "all", week: str | None = None,
) -> dict:
    try:
        dir_fd = os.open(evals_dir, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return _bundle("no dir", [], 0)
    try:
        return _collect(dir_fd, epoch, project, week)
    finally:
        os.close(dir_fd)


def _collect(dir_fd: int, epoch: float | None, project: str, week: str | None) -> dict:
    with os.scandir(dir_fd) as entries:
        names = [entry.name for entry in entries]
    skipped = 0
    dated: list[str] = []
    for name in names:
        if not name.startswith("weekly-") or ".json" not in name:
            continue
        day = _week(name)
        if day is None:
            skipped += 1
        elif week is None or day == week:
            dated.append(name)
    weeks: list[dict] = []
    sections = {}
    for name in sorted(dated, reverse=True):
        if len(weeks) == KEEP:
            break
        report = _read(dir_fd, name)
        if report is None:
            skipped += 1
            continue
        if not weeks:
            sections = _rollups(report) if project == "all" else {}
            scorecard = _release_scorecard(report, project)
        weeks.append(_week_record(name, report, project))

    if not weeks:
        return _bundle("no snapshots", [], skipped)
    newest = _bundle("ok", weeks[:1], skipped + len(weeks) - 1)
    bundle = _bundle("ok", weeks, skipped)
    for key, value in sections.items():
        candidate = {**newest, key: value}
        if _fits(candidate, epoch):
            newest = candidate
            bundle[key] = value
    while bundle["weeks"] and not _fits(bundle, epoch):
        bundle["weeks"].pop()
        bundle["skipped"] += 1
    if not bundle["weeks"]:
        return _bundle("no snapshots", [], bundle["skipped"])
    candidate = {**bundle, "release_scorecard": scorecard}
    return candidate if _fits(candidate, epoch) else bundle


def _fits(bundle: dict, epoch: float | None) -> bool:
    return len(evals_json(bundle, epoch).encode("utf-8")) <= MAX_BUNDLE_BYTES


def evals_json(bundle: dict | None, epoch: float | None = None) -> str:
    """Compact JSON with <, > and & written as JSON escapes, as tickets.json is."""
    text = json.dumps(
        {**(bundle if bundle is not None else _bundle("no dir", [], 0)), "generated_at_epoch": epoch},
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") + "\n"


def _bundle(state: str, weeks: list[dict], skipped: int) -> dict:
    return {"schema": SCHEMA, "state": state, "weeks": list(weeks), "skipped": skipped}


def _week(name: str) -> str | None:
    match = NAME.fullmatch(name)
    if match is None:
        return None
    try:
        date.fromisoformat(match.group(1))
    except ValueError:
        return None
    return match.group(1)


def _read(dir_fd: int, name: str) -> dict | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        if info.st_size > MAX_SNAPSHOT_BYTES:
            return None
        data = handle.read(MAX_SNAPSHOT_BYTES + 1)
    if len(data) > MAX_SNAPSHOT_BYTES:
        return None
    try:
        report = json.loads(data.decode("utf-8"), parse_constant=_reject)
    except (ValueError, RecursionError):
        return None
    if not isinstance(report, dict) or not isinstance(report.get("metrics"), dict):
        return None
    return report


def _window(report: dict) -> dict:
    window = report.get("window")
    if not isinstance(window, dict):
        return {}
    return {key: stamp for key in WINDOW if (stamp := _time(window.get(key))) is not None}


def _week_record(name: str, report: dict, project: str) -> dict:
    window = _window(report)
    metrics = report["metrics"] if project == "all" else {}
    return {
        "week": _week(name),
        "since": window.get("since"),
        "until": window.get("until"),
        "metrics": {key: _value(metrics[key]) for key in METRIC_KEYS if key in metrics},
    }


def _rollups(report: dict) -> dict:
    sections = {}
    for key, shape in GLOBAL_ROLLUPS.items():
        try:
            sections[key] = _project(shape, report[key])
        except (KeyError, ValueError):
            continue
    return sections


def _v1_scorecard(report: object) -> dict | None:
    card = report.get("release_scorecard") if isinstance(report, dict) else None
    if isinstance(card, dict) and type(card.get("version")) is int and card["version"] == 1:
        return card
    return None


def _score_row(rows: object, project: str, *, total: bool) -> dict | None:
    if not isinstance(rows, list):
        raise ValueError("invalid scorecard rows")
    for row in rows:
        if not isinstance(row, dict) or row.get("project") != project:
            continue
        if total:
            if row.get("period") != "all":
                continue
            result = _project_fields(TOTAL, row)
            if any(result[key]["label"] not in ("measured", "estimated", "unavailable") for key in SCORE_FIELDS):
                raise ValueError("invalid scorecard label")
        else:
            result = _project_fields(COMPARISON, row)
            if result["assessment"] not in ("unchanged", "insufficient", "regressed", "improved", "mixed"):
                raise ValueError("invalid scorecard assessment")
        return result
    return None


def _release_scorecard(report: dict, project: str) -> dict:
    card = _v1_scorecard(report)
    result = {"project": _project("text", project), "state": "unsupported"}
    if card is None:
        return result
    result.update(version=1, window=_window(report))
    try:
        current = _score_row(card["rows"], project, total=True)
        if current is not None:
            result["current"] = current
        result["state"] = "no data" if current is None else "no baseline"
        if "baseline" not in report:
            return result
        baseline = _v1_scorecard(report["baseline"])
        if baseline is None:
            return {**result, "state": "unsupported baseline"}
        result["baseline_window"] = _window(report["baseline"])
        before = _score_row(baseline["rows"], project, total=True)
        if before is not None:
            result["baseline"] = before
        comparison = _score_row(card["comparison"], project, total=False)
        if comparison is not None:
            result.update(state="ok", comparison=comparison)
    except (KeyError, ValueError):
        result["state"] = "invalid"
    return result


def _optional(field: object) -> bool:
    return field == "optional_number" or isinstance(field, dict) and list(field) == ["$optional"]


def _project_fields(shape: dict, value: dict) -> dict:
    return {key: _project(field, value[key]) for key, field in shape.items() if key in value or not _optional(field)}


def _project(shape: object, value: object) -> object:
    if isinstance(shape, dict) and list(shape) == ["$optional"]:
        return _project(shape["$optional"], value)
    if isinstance(shape, dict) and isinstance(value, dict):
        return _project_fields(shape, value)
    if isinstance(shape, list) and isinstance(value, list):
        return [_project(shape[0], row) for row in value]
    if shape == "text" and isinstance(value, str):
        from lib.redact import redact

        return redact(value)
    if shape == "count" and type(value) is int and 0 <= value < 2**53:
        return value
    if shape in ("nullable_number", "optional_number") and value is None:
        return None
    if shape in ("number", "nullable_number", "optional_number") and value is not None and _value(value) != UNRECORDED:
        return value
    raise ValueError("invalid rollup field")


def _reject(constant: str) -> object:
    raise ValueError(f"{constant} is not a number")


def _value(value: object) -> object:
    if value is None:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            float(value)
        except OverflowError:
            return UNRECORDED
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return UNRECORDED


def _time(value: object) -> str | None:
    return value if isinstance(value, str) and TIME.fullmatch(value) else None
