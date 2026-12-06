from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib.pstack_pin import ROOT

SKILL_ROOT = ROOT / "skills" / "factory" / "verify-factory"
CLASSIFIER = SKILL_ROOT / "browser_errors.py"
ORIGIN = "http://127.0.0.1:8787"
SESSION = f"{ORIGIN}/api/session"
ECHO_TEXT = "Failed to load resource: the server responded with a status of 404 (Not Found)"
SESSION_404 = {"kind": "response", "method": "GET", "url": SESSION, "status": 404}
SESSION_ECHO = {"kind": "console", "type": "error", "text": ECHO_TEXT, "url": SESSION}


def _check(tmp_path: Path, events: list[dict], *, read_only: bool = True) -> tuple[int, dict]:
    log = tmp_path / "browser-events.json"
    log.write_text(json.dumps(events), encoding="utf-8")
    args = [sys.executable, "-B", str(CLASSIFIER), "--origin", ORIGIN, str(log)]
    if read_only:
        args.insert(-1, "--read-only")
    run = subprocess.run(args, capture_output=True, text=True, check=False)
    assert run.returncode in (0, 1), run.stderr
    return run.returncode, json.loads(run.stdout)


def test_allowed_session_404_and_its_echo_pass_in_either_order(tmp_path: Path) -> None:
    for events in ([SESSION_404, SESSION_ECHO], [SESSION_ECHO, SESSION_404]):
        assert _check(tmp_path, events) == (0, {"pass": True, "allowed": events, "unexpected": []})


def test_allowed_session_404_without_echo_passes(tmp_path: Path) -> None:
    assert _check(tmp_path, [SESSION_404]) == (0, {"pass": True, "allowed": [SESSION_404], "unexpected": []})


def test_a_reload_pairs_each_echo_with_its_own_response(tmp_path: Path) -> None:
    code, report = _check(tmp_path, [SESSION_404, SESSION_ECHO, SESSION_404, SESSION_ECHO])
    assert (code, len(report["allowed"]), report["unexpected"]) == (0, 4, [])
    code, report = _check(tmp_path, [SESSION_404, SESSION_ECHO, SESSION_ECHO])
    assert (code, report["unexpected"]) == (1, [SESSION_ECHO])


NEGATIVE = {
    "POST /api/session 404": [{**SESSION_404, "method": "POST"}],
    "GET /api/session 500": [{**SESSION_404, "status": 500}],
    "GET /other 404": [{**SESSION_404, "url": f"{ORIGIN}/other"}],
    "GET /api/session?x 404": [{**SESSION_404, "url": f"{SESSION}?x=1"}],
    "foreign-origin /api/session 404": [{**SESSION_404, "url": "http://127.0.0.1:9999/api/session"}],
    "console-only echo without a response": [SESSION_ECHO],
    "echo for a different resource": [SESSION_404, {**SESSION_ECHO, "url": f"{ORIGIN}/favicon.ico"}],
    "echo with a different status text": [SESSION_404, {**SESSION_ECHO, "text": ECHO_TEXT.replace("404 (Not Found)", "500 (Internal Server Error)")}],
    "console error beside an allowed response": [SESSION_404, SESSION_ECHO, {"kind": "console", "type": "error", "text": "boom", "url": f"{ORIGIN}/backlog.js"}],
    "page error beside an allowed response": [SESSION_404, SESSION_ECHO, {"kind": "pageerror", "text": "TypeError: x is undefined"}],
    "CSP violation": [{"kind": "console", "type": "error", "text": "Refused to load the script because it violates the following Content Security Policy directive", "url": f"{ORIGIN}/backlog.html"}],
    "unknown event kind": [{"kind": "requestfailed", "url": SESSION}],
}


@pytest.mark.parametrize("events", list(NEGATIVE.values()), ids=list(NEGATIVE))
def test_every_other_browser_error_fails(tmp_path: Path, events: list[dict]) -> None:
    code, report = _check(tmp_path, events)
    assert (code, report["pass"]) == (1, False)
    assert report["unexpected"]


def test_session_404_fails_when_the_run_is_not_read_only(tmp_path: Path) -> None:
    code, report = _check(tmp_path, [SESSION_404, SESSION_ECHO], read_only=False)
    assert (code, report["allowed"], report["unexpected"]) == (1, [], [SESSION_404, SESSION_ECHO])


def test_ok_responses_and_non_error_console_lines_are_not_errors(tmp_path: Path) -> None:
    events = [
        {"kind": "response", "method": "GET", "url": f"{ORIGIN}/status.json", "status": 200},
        {"kind": "console", "type": "warning", "text": "slow", "url": f"{ORIGIN}/backlog.js"},
    ]
    assert _check(tmp_path, events) == (0, {"pass": True, "allowed": [], "unexpected": []})


def test_skill_and_backlog_journey_name_the_same_check() -> None:
    command = "python3 -B skills/factory/verify-factory/browser_errors.py"
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    journey = (SKILL_ROOT / "features" / "dashboard-backlog-gates.md").read_text(encoding="utf-8")
    for text in (skill, journey):
        assert command in text
        assert "favicon.ico" in text
    assert "context.route('**/favicon.ico'" in skill
    assert "page.on('console'" in skill and "m.location().url" in skill
    assert "Allow the console error" not in skill + journey
    assert "Reload" in journey and "#project=maxharris1/cleffy" in journey
