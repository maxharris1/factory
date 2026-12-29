"""Last-mile, read-only evidence for projects declaring CI branches."""
from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatchcase
from urllib.parse import quote

WAIT = "base-ci"
GRACE = 600


def _rows(payload: object, key: str) -> list[dict]:
    if not isinstance(payload, dict):
        raise ValueError("missing CI response")
    rows = payload.get(key)
    if (not isinstance(rows, list) or type(payload.get("total_count")) is not int
            or len(rows) != payload["total_count"] or not all(isinstance(r, dict) for r in rows)):
        raise ValueError("incomplete CI response")
    return rows


Required = set[tuple[str, int | None]]


def _required(rules: list, branch: dict) -> Required:
    required: Required = set()

    def add(name, app=None):
        if not isinstance(name, str) or not name:
            raise ValueError("invalid required context")
        if app is not None and (type(app) is not int or (app < 1 and app != -1)):
            raise ValueError("invalid required integration")
        required.add((name, None if app == -1 else app))

    classic = branch.get("protection", {}).get("required_status_checks", {})
    for context in classic.get("contexts", []):
        add(context)
    for item in classic.get("checks", []):
        add(item["context"], item.get("app_id"))
    for rule in rules:
        if rule["type"] == "required_status_checks":
            for item in rule["parameters"]["required_status_checks"]:
                add(item["context"], item.get("integration_id"))
    return required


def _checks_green(read: Callable, sha: str, patterns: tuple[str, ...], required: Required) -> bool:
    rows = _rows(read(f"commits/{sha}/check-runs?filter=latest&per_page=100"), "check_runs")
    if any(r.get("head_sha") != sha or r.get("status") != "completed"
           or r.get("conclusion") not in ("success", "neutral", "skipped") for r in rows):
        return False
    combined = read(f"commits/{sha}/status?per_page=100")
    statuses = _rows(combined, "statuses")
    if combined.get("sha") != sha or (statuses and combined.get("state") != "success"):
        return False
    if any(s.get("state") != "success" for s in statuses):
        return False
    passed = [r["name"] for r in rows if r["conclusion"] == "success"]
    if not passed:
        return False
    for pattern in patterns:
        matches = [r for r in rows if fnmatchcase(r["name"], pattern)]
        if not matches or any(r["conclusion"] != "success" for r in matches):
            return False
    contexts = {s["context"] for s in statuses}
    for name, app in required:
        matches = [r for r in rows if r["name"] == name]
        if any(r["conclusion"] != "success" for r in matches):
            return False
        if app is None:
            if not matches and name not in contexts:
                return False
        elif not any((r.get("app") or {}).get("id") == app for r in matches):
            # Commit statuses alone do not establish a particular integration.
            return False
    return True


def blocker(read: Callable, base: str, head: str, patterns: tuple[str, ...]) -> str | None:
    """Use fresh GitHub reads only. Partial pages and transport errors are waits."""
    branch = quote(base, safe="")
    snapshot = read(f"branches/{branch}")
    tip = snapshot["commit"]["sha"]
    if len(tip) != 40 or not all(c in "0123456789abcdef" for c in tip):
        raise ValueError("invalid base tip")
    rules = read(f"rules/branches/{branch}?per_page=100")
    if not isinstance(rules, list) or len(rules) >= 100:
        raise ValueError("incomplete branch rules")
    if any(rule["type"] in ("update", "lock_branch") for rule in rules):
        return "branch update restriction active"
    required = _required(rules, snapshot)
    workflows = _rows(read(f"actions/runs?event=push&branch={branch}&head_sha={tip}&per_page=100"), "workflow_runs")
    if not workflows or any(
        row.get("head_sha") != tip or row.get("head_branch") != base or row.get("event") != "push"
        or row.get("status") != "completed" or row.get("conclusion") != "success" for row in workflows
    ):
        return f"push CI not verified at {tip[:12]}"
    for label, revision in (("base", tip), ("candidate", head)):
        if not _checks_green(read, revision, patterns, required):
            return f"{label} checks not verified at {revision[:12]}"
    if read(f"rules/branches/{branch}?per_page=100") != rules:
        return "branch restrictions changed during CI verification"
    if read(f"branches/{branch}")["commit"]["sha"] != tip:
        return "base changed during CI verification"
    return None
