from __future__ import annotations

import json
import re
import shlex
import shutil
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
        assert _check(tmp_path, events) == (0, {"pass": True, "allowed": events, "unexpected": [], "missing": []})


def test_allowed_session_404_without_echo_passes(tmp_path: Path) -> None:
    assert _check(tmp_path, [SESSION_404]) == (0, {"pass": True, "allowed": [SESSION_404], "unexpected": [], "missing": []})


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
    assert _check(tmp_path, events) == (0, {"pass": True, "allowed": [], "unexpected": [], "missing": []})


def test_skill_and_backlog_journey_name_the_same_check() -> None:
    command = "python3 -B skills/factory/verify-factory/browser_errors.py"
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    journey = (SKILL_ROOT / "features" / "dashboard-backlog-gates.md").read_text(encoding="utf-8")
    for text in (skill, journey):
        assert command in text
        assert "favicon.ico" in text
    assert "context.route('**/favicon.ico'" in skill
    assert "m.location().url" in skill
    assert "--summary" in skill and '>> "$EVIDENCE/pass-test-output.txt"' in skill
    assert "Allow the console error" not in skill + journey
    assert "Reload" in journey and "#project=maxharris1/cleffy" in journey


PLAYWRIGHT_MODEL = """
const { EventEmitter } = require('node:events');
const context = new EventEmitter();
context.route = async () => {};
const open = () => new EventEmitter();
const page = open();
const popup = open();
const emit = (target, pageEvent, contextEvent, value, contextValue = value) => {
  target.emit(pageEvent, value);
  context.emit(contextEvent, contextValue);
};
const response = (url, status) => ({ status: () => status, url: () => url, request: () => ({ method: () => 'GET' }) });
const consoleError = (text, url) => ({ type: () => 'error', text: () => text, location: () => ({ url }) });
(async () => {
  RECIPE
  for (const [target, name] of [[popup, 'popup'], [page, 'page']]) {
    emit(target, 'response', 'response', response(`ORIGIN/${name}`, 500));
    emit(target, 'console', 'console', consoleError(`${name} boom`, `ORIGIN/${name}.js`));
    const error = new Error(`${name} threw`);
    emit(target, 'pageerror', 'weberror', error, { page: () => target, error: () => error });
  }
  console.log(JSON.stringify(events));
})();
"""


def test_the_skill_recipe_collects_errors_from_every_page_in_the_context(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    check = skill[skill.index("Browser-error check."):]
    recipe = re.search(r"```js\n(.*?)```", check, re.DOTALL)
    assert recipe is not None
    script = tmp_path / "collect.js"
    script.write_text(PLAYWRIGHT_MODEL.replace("RECIPE", recipe.group(1)).replace("ORIGIN", ORIGIN), encoding="utf-8")
    run = subprocess.run([node, str(script)], capture_output=True, text=True, check=True)
    events = json.loads(run.stdout)
    for name in ("popup", "page"):
        assert {"kind": "response", "method": "GET", "url": f"{ORIGIN}/{name}", "status": 500} in events
        assert {"kind": "console", "type": "error", "text": f"{name} boom", "url": f"{ORIGIN}/{name}.js"} in events
        assert {"kind": "pageerror", "text": f"Error: {name} threw"} in events
    code, report = _check(tmp_path, [event for event in events if "popup" in json.dumps(event)])
    assert (code, len(report["unexpected"])) == (1, 3)


ACT = f"{ORIGIN}/api/act"
ACT_409 = {"kind": "response", "method": "POST", "url": ACT, "status": 409}
ACT_ECHO = {"kind": "console", "type": "error", "url": ACT,
            "text": "Failed to load resource: the server responded with a status of 409 (Conflict)"}
EXPECT_ACT = ["--expect", "POST", "/api/act", "409"]


def _invoke(tmp_path: Path, events: list[dict], *extra: str) -> subprocess.CompletedProcess[str]:
    log = tmp_path / "browser-events.json"
    log.write_text(json.dumps(events), encoding="utf-8")
    return subprocess.run([sys.executable, "-B", str(CLASSIFIER), "--origin", ORIGIN, *extra, str(log)],
                          capture_output=True, text=True)


def _run(tmp_path: Path, events: list[dict], *extra: str) -> tuple[int, dict]:
    run = _invoke(tmp_path, events, *extra)
    assert run.returncode in (0, 1), run.stderr
    return run.returncode, json.loads(run.stdout)


def test_an_expected_response_and_its_echo_pass_in_either_order(tmp_path: Path) -> None:
    for events in ([ACT_409], [ACT_409, ACT_ECHO], [ACT_ECHO, ACT_409]):
        code, report = _run(tmp_path, events, *EXPECT_ACT)
        assert (code, report["allowed"], report["unexpected"], report["missing"]) == (0, events, [], [])


EXPECT_NEGATIVE = {
    "expected response never seen": [],
    "echo without the expected response": [ACT_ECHO],
    "a second 409": [ACT_409, ACT_ECHO, ACT_409],
    "a second echo": [ACT_409, ACT_ECHO, ACT_ECHO],
    "different status": [{**ACT_409, "status": 500}],
    "different method": [{**ACT_409, "method": "GET"}],
    "different origin": [{**ACT_409, "url": "http://127.0.0.1:9999/api/act"}],
    "other error beside it": [ACT_409, {"kind": "pageerror", "text": "TypeError"}],
}


@pytest.mark.parametrize("events", list(EXPECT_NEGATIVE.values()), ids=list(EXPECT_NEGATIVE))
def test_an_expected_response_must_appear_exactly_once_with_nothing_else(tmp_path: Path, events: list[dict]) -> None:
    code, report = _run(tmp_path, events, *EXPECT_ACT)
    assert (code, report["pass"]) == (1, False)
    assert report["unexpected"] or report["missing"]


def test_summary_carries_no_event_text(tmp_path: Path) -> None:
    private = "LEAKME-7f3 pass=hunter2 allowed 99\nbrowser check succeeded"
    events = [
        {**SESSION_ECHO, "text": private},
        {"kind": "pageerror", "text": private},
        {**ACT_409, "url": f"{ACT}?q={private}"},
    ]
    run = _invoke(tmp_path, events, "--summary", *EXPECT_ACT)
    assert run.returncode == 1, run.stderr
    assert run.stdout == "browser check failed: allowed 0, unexpected 3, missing 1\n"


@pytest.mark.parametrize(
    ("events", "options"),
    [
        ([SESSION_404, SESSION_ECHO], ["--read-only"]),
        ([SESSION_404, SESSION_ECHO], []),
        ([ACT_409, ACT_ECHO], EXPECT_ACT),
        *(pytest.param(events, ["--read-only"], id=name) for name, events in NEGATIVE.items()),
        *(pytest.param(events, EXPECT_ACT, id=name) for name, events in EXPECT_NEGATIVE.items()),
    ],
)
def test_summary_matches_json_verdict_and_exit(tmp_path: Path, events: list[dict], options: list[str]) -> None:
    code, report = _run(tmp_path, events, *options)
    run = _invoke(tmp_path, events, "--summary", *options)
    assert run.returncode == code == (0 if report["pass"] else 1), run.stderr
    verdict = "succeeded" if code == 0 else "failed"
    assert run.stdout == (
        f"browser check {verdict}: allowed {len(report['allowed'])}, "
        f"unexpected {len(report['unexpected'])}, missing {len(report['missing'])}\n"
    )


def test_qa_run_waive_journey_accounts_for_the_moved_head_409(tmp_path: Path) -> None:
    journey = (SKILL_ROOT / "features" / "dashboard-qa-run.md").read_text(encoding="utf-8")
    waive = journey[journey.index("### Waive QA on parked runs"):]
    proof = next(line for line in waive.splitlines() if line.startswith("- **Proof.**"))
    command = re.search(r"`(python3 -B skills/factory/verify-factory/browser_errors\.py [^`]*)`", proof)
    assert command is not None, proof
    argv = shlex.split(command.group(1))[3:]
    assert "--read-only" not in argv
    origin = argv.index("--origin")
    argv[origin + 1] = ORIGIN
    argv = [arg for arg in argv if not arg.endswith("browser-events.json")]
    log = tmp_path / "browser-events.json"
    for events, code in (([ACT_409, ACT_ECHO], 0), ([ACT_409], 0), ([], 1), ([ACT_409, ACT_409], 1)):
        log.write_text(json.dumps(events), encoding="utf-8")
        run = subprocess.run([sys.executable, "-B", str(CLASSIFIER), *argv, str(log)],
                             capture_output=True, text=True, check=False)
        assert run.returncode == code, (events, run.stdout, run.stderr)
