from __future__ import annotations

import ast
import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from lib.qa_runners import registered
from lib.qa_runners.grok_cli_lifecycle import (
    BoundRun,
    GrokCliLifecycle,
    GrokCliLifecycleConfig,
    RunObservation,
)

AGENT_ID = "agent-1"
RUN_ID = "run-123"
ACCOUNT = "personal-acct"


def _item(run_id: str = RUN_ID, account: str = ACCOUNT, status: str = "running") -> dict[str, Any]:
    return {"id": run_id, "account": account, "status": status}


def _page(runs: list[dict[str, Any]], next_cursor: str | None = None) -> dict[str, Any]:
    return {"runs": runs, "next_cursor": next_cursor}


def _j(payload: Any, *, exit_code: int = 0, stderr: str = "") -> dict[str, Any]:
    return {"exit_code": exit_code, "stdout": json.dumps(payload), "stderr": stderr}


def _raw(stdout: str = "", *, stderr: str = "", exit_code: int = 0, sleep: float = 0.0, repeat: int = 1) -> dict[str, Any]:
    return {"exit_code": exit_code, "stdout": stdout, "stderr": stderr, "sleep": sleep, "repeat": repeat}


def _write_fake_grok(tmp_path: Path, scenario: dict[str, dict[str, Any]]) -> tuple[Path, Path]:
    scenario_path = tmp_path / "scenario.json"
    log_path = tmp_path / "invocations.jsonl"
    cli_path = tmp_path / "fake-grok"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    script = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path

SCENARIO, LOG = Path({str(scenario_path)!r}), Path({str(log_path)!r})
argv = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"argv": argv, "env_keys": sorted(os.environ), "home": os.environ.get("HOME")}}) + "\\n")
    handle.flush()

data = json.loads(SCENARIO.read_text(encoding="utf-8"))
if argv[:2] == ["cloud", "get"]:
    key = "get"
elif argv[:2] == ["cloud", "list"]:
    cursor = argv[argv.index("--cursor") + 1] if "--cursor" in argv else ""
    key = f"list:{{cursor}}" if cursor else "list"
else:
    key = "unknown"

resp = data.get(key, {{"exit_code": 2, "stdout": "", "stderr": f"unexpected key: {{key}}"}})
if resp.get("sleep"):
    time.sleep(float(resp["sleep"]))
if resp.get("stdout"):
    sys.stdout.write(resp["stdout"] * int(resp.get("repeat", 1)))
    sys.stdout.flush()
if resp.get("stderr"):
    sys.stderr.write(resp["stderr"])
    sys.stderr.flush()
raise SystemExit(int(resp.get("exit_code", 0)))
"""
    cli_path.write_text(script, encoding="utf-8")
    cli_path.chmod(cli_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return cli_path, log_path


def _read_log(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]


def _make_lifecycle(
    tmp_path: Path,
    scenario: dict[str, dict[str, Any]],
    *,
    bind: bool = True,
    timeout_seconds: float = 2.0,
    max_output_bytes: int = 4096,
    max_list_pages: int = 2,
    max_list_items: int = 20,
    extra_env: dict[str, str] | None = None,
) -> tuple[GrokCliLifecycle, Path, Path]:
    cli_path, log_path = _write_fake_grok(tmp_path, scenario)
    home = tmp_path / "isolated-home"
    home.mkdir(exist_ok=True)
    config = GrokCliLifecycleConfig(
        cli_binary=str(cli_path),
        home=home,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        max_list_pages=max_list_pages,
        max_list_items=max_list_items,
        extra_env=extra_env or {},
    )
    lifecycle = GrokCliLifecycle(config)
    if bind:
        lifecycle.register_run(BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account=ACCOUNT))
    return lifecycle, log_path, home


SCENARIOS: list[tuple[str, dict[str, Any], dict[str, Any], str, str, str, str]] = [
    ("active", {"get": _j(_item(status="running")), "list": _j(_page([_item(status="running")]))}, {}, "active", "matched", "running", "running"),
    ("list-active-when-get-fails", {"get": _raw(stderr="temporary error", exit_code=1), "list": _j(_page([_item(status="running")]))}, {}, "active", "matched", "running", "running"),
    ("ended", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")]))}, {}, "ended", "matched", "ended", "completed"),
    ("ended-on-page-2", {"get": _j(_item(status="stopped")), "list": _j(_page([_item(run_id="other-1")], "p2")), "list:p2": _j(_page([_item(status="stopped")]))}, {}, "ended", "matched", "ended", "stopped"),
    ("pagination-truncated-unseen", {"get": _raw(stderr="run not found", exit_code=1), "list": _j(_page([_item(run_id="other-1")], "p2")), "list:p2": _j(_page([_item(run_id="other-2")], "p3"))}, {"max_list_pages": 2}, "unknown", "list-truncated", "running", "unknown"),
    ("pagination-truncated-with-get-ended", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")], "p2")), "list:p2": _j(_page([_item(run_id="other-2")], "p3"))}, {"max_list_pages": 2}, "unknown", "list-truncated", "running", "unknown"),
    ("max-list-items-truncated-with-get-ended", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed"), _item(run_id="o1"), _item(run_id="o2")]))}, {"max_list_items": 2}, "unknown", "list-truncated", "running", "unknown"),
    ("empty-listing", {"get": _j(_item(status="completed")), "list": _j(_page([]))}, {}, "unknown", "not-listed", "running", "unknown"),
    ("missing-run-not-found", {"get": _raw(stderr="error: run not found", exit_code=1), "list": _j(_page([]))}, {}, "unknown", "cli-failed", "running", "unknown"),
    ("malformed-json", {"get": _raw("{not-valid-json"), "list": _j(_page([_item(status="completed")]))}, {}, "unknown", "malformed", "running", "unknown"),
    ("wrong-typed-fields", {"get": _j({"id": 123, "account": ACCOUNT, "status": "completed"}), "list": _j(_page([_item(status="completed")]))}, {}, "unknown", "malformed", "running", "unknown"),
    ("get-mismatched-run-id", {"get": _j(_item(run_id="different-run", status="completed")), "list": _j(_page([_item(status="completed")]))}, {}, "unknown", "malformed", "running", "unknown"),
    ("oversize-stdout", {"get": _raw("x" * 1024, repeat=200), "list": _j(_page([_item(status="completed")]))}, {"max_output_bytes": 128}, "unknown", "oversize", "running", "unknown"),
    ("auth-failure", {"get": _raw(stderr="HTTP 401 Unauthorized: login required", exit_code=1), "list": _raw(stderr="HTTP 401 Unauthorized: login required", exit_code=1)}, {}, "unknown", "auth-failed", "running", "unknown"),
    ("local-exit-zero-empty-output", {"get": _raw(""), "list": _raw("")}, {}, "unknown", "no-remote-evidence", "running", "unknown"),
    ("unrecognized-status", {"get": _j(_item(status="paused")), "list": _j(_page([_item(status="paused")]))}, {}, "unknown", "unrecognized-status", "running", "unknown"),
    ("timeout", {"get": _raw(stdout=json.dumps(_item(status="completed")), sleep=1.5), "list": _j(_page([_item(status="completed")]))}, {"timeout_seconds": 0.15}, "unknown", "timeout", "running", "unknown"),
    ("get-ended-vs-list-active", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="running")]))}, {}, "conflicting", "get-list-disagree", "running", "unknown"),
    ("get-active-vs-list-ended", {"get": _j(_item(status="queued")), "list": _j(_page([_item(status="failed")]))}, {}, "conflicting", "get-list-disagree", "running", "unknown"),
    ("duplicate-attempts", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed"), _item(status="completed")]))}, {}, "conflicting", "duplicate-attempts", "running", "unknown"),
    ("account-mismatch-on-get", {"get": _j(_item(account="wrong-acct", status="completed")), "list": _j(_page([_item(status="completed")]))}, {}, "conflicting", "account-mismatch", "running", "unknown"),
    ("account-mismatch-on-list", {"get": _j(_item(status="completed")), "list": _j(_page([_item(account="wrong-acct", status="completed")]))}, {}, "conflicting", "account-mismatch", "running", "unknown"),
    ("unbound-agent-id", {}, {"bind": False}, "unknown", "unbound-run", "running", "unknown"),
    ("list-duplicate-next-cursor", {"get": _j(_item(status="completed")), "list": _raw('{"runs":[{"id":"run-123","account":"personal-acct","status":"completed"}],"next_cursor":"p2","next_cursor":null}')}, {}, "unknown", "malformed", "running", "unknown"),
    ("list-page-2-duplicate-next-cursor", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")], "p2")), "list:p2": _raw('{"runs":[],"next_cursor":"p3","next_cursor":null}')}, {}, "unknown", "malformed", "running", "unknown"),
    ("list-item-duplicate-status", {"get": _j(_item(status="completed")), "list": _raw('{"runs":[{"id":"run-123","account":"personal-acct","status":"running","status":"completed"}],"next_cursor":null}')}, {}, "unknown", "malformed", "running", "unknown"),
    ("get-duplicate-status", {"get": _raw('{"id":"run-123","account":"personal-acct","status":"running","status":"completed"}'), "list": _j(_page([_item(status="completed")]))}, {}, "unknown", "malformed", "running", "unknown"),
    ("get-non-json-constant-nan", {"get": _raw('{"id":"run-123","account":"personal-acct","status":"completed","elapsed":NaN}'), "list": _j(_page([_item(status="completed")]))}, {}, "unknown", "malformed", "running", "unknown"),
    ("list-non-json-constant-infinity", {"get": _j(_item(status="completed")), "list": _raw('{"runs":[{"id":"run-123","account":"personal-acct","status":"completed"}],"next_cursor":null,"elapsed":Infinity}')}, {}, "unknown", "malformed", "running", "unknown"),
    ("list-page-2-non-json-constant-neg-infinity", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")], "p2")), "list:p2": _raw('{"runs":[],"next_cursor":null,"elapsed":-Infinity}')}, {}, "unknown", "malformed", "running", "unknown"),
    ("get-float-overflow-non-finite", {"get": _raw('{"id":"run-123","account":"personal-acct","status":"completed","elapsed":1e1000}'), "list": _j(_page([_item(status="completed")]))}, {}, "unknown", "malformed", "running", "unknown"),
    ("ended-with-finite-float-and-nested-unique-keys", {"get": _raw('{"id":"run-123","account":"personal-acct","status":"completed","elapsed":12.5,"meta":{"step":2,"nested":[[[1]]]}}'), "list": _raw('{"runs":[{"id":"run-123","account":"personal-acct","status":"completed","elapsed":12.5}],"next_cursor":null,"meta":{"count":1}}')}, {}, "ended", "matched", "ended", "completed"),
    ("deeply-nested-array-get", {"get": _raw("[" * 10000 + "]" * 10000), "list": _j(_page([_item(status="completed")]))}, {"max_output_bytes": 65536}, "unknown", "malformed", "running", "unknown"),
    ("deeply-nested-array-list", {"get": _j(_item(status="completed")), "list": _raw("[" * 10000 + "]" * 10000)}, {"max_output_bytes": 65536}, "unknown", "malformed", "running", "unknown"),
    ("deeply-nested-object-get", {"get": _raw('{"a":' * 5000 + '1' + '}' * 5000), "list": _j(_page([_item(status="completed")]))}, {"max_output_bytes": 65536}, "unknown", "malformed", "running", "unknown"),
    ("unencodable-cursor-udfff", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")], "\udfff"))}, {}, "unknown", "malformed", "running", "unknown"),
    ("unencodable-cursor-surrogateescape", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")], "\udc80"))}, {}, "unknown", "malformed", "running", "unknown"),
]


@pytest.mark.parametrize(
    ("name", "scenario", "overrides", "expected_state", "expected_reason", "expected_status", "expected_remote_status"),
    SCENARIOS,
    ids=[row[0] for row in SCENARIOS],
)
def test_observe_and_status_scenarios(
    tmp_path: Path,
    name: str,
    scenario: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    expected_state: str,
    expected_reason: str,
    expected_status: str,
    expected_remote_status: str,
) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, scenario, **overrides)

    obs = lifecycle.observe_run(AGENT_ID)
    assert isinstance(obs, RunObservation)
    assert obs.state == expected_state
    assert obs.reason == expected_reason
    assert obs.remote_status == expected_remote_status
    if overrides.get("bind", True):
        assert obs.account == ACCOUNT
        assert obs.run_id == RUN_ID
    else:
        assert _read_log(log_path) == []

    assert lifecycle.status(AGENT_ID) == expected_status


def test_env_allowlist_strips_ambient_keys_and_never_leaks_raw_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "sentinel-secret-value-do-not-leak"
    raw_stdout_marker = "RAW_STDOUT_MARKER_9911"
    raw_stderr_marker = "RAW_STDERR_MARKER_8822"
    monkeypatch.setenv("XAI_API_KEY", sentinel)
    monkeypatch.setenv("GROK_API_KEY", sentinel)
    monkeypatch.setenv("UNRELATED_AMBIENT_VAR", sentinel)

    scenario = {
        "get": _raw(f"not-json {raw_stdout_marker} {sentinel}", stderr=f"auth failed {raw_stderr_marker} {sentinel}", exit_code=1),
        "list": _raw(f"not-json {raw_stdout_marker} {sentinel}", stderr=f"unauthorized {raw_stderr_marker} {sentinel}", exit_code=1),
    }
    lifecycle, log_path, home = _make_lifecycle(tmp_path, scenario, extra_env={"SAFE_OPT": "1"})

    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.state == "unknown"
    assert obs.reason == "auth-failed"
    for forbidden in (sentinel, raw_stdout_marker, raw_stderr_marker):
        assert forbidden not in repr(obs)

    entries = _read_log(log_path)
    assert len(entries) == 2
    for entry in entries:
        assert "XAI_API_KEY" not in entry["env_keys"]
        assert "GROK_API_KEY" not in entry["env_keys"]
        assert "UNRELATED_AMBIENT_VAR" not in entry["env_keys"]
        assert "SAFE_OPT" in entry["env_keys"]
        assert entry["home"] == str(home)


@pytest.mark.parametrize(
    "bad_env",
    [{"XAI_API_KEY": "x"}, {"GROK_API_KEY": "x"}, {"CUSTOM_API_KEY": "x"}, {"SESSION_TOKEN": "x"}, {"CLIENT_SECRET": "x"}],
)
def test_config_rejects_forbidden_extra_env(tmp_path: Path, bad_env: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, extra_env=bad_env)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout_seconds": 0}, {"timeout_seconds": -1}, {"timeout_seconds": True},
        {"max_output_bytes": 0}, {"max_output_bytes": -10},
        {"max_list_pages": 0}, {"max_list_items": 0}, {"cli_binary": ""},
    ],
)
def test_config_rejects_invalid_caps(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        GrokCliLifecycleConfig(cli_binary=kwargs.pop("cli_binary", "grok"), home=tmp_path, **kwargs)


def test_single_invocation_per_source_and_page_without_retries(tmp_path: Path) -> None:
    paged_scenario = {
        "get": _j(_item(status="completed")),
        "list": _j(_page([_item(run_id="other-1")], "c2")),
        "list:c2": _j(_page([_item(status="completed")])),
    }
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, paged_scenario)
    assert lifecycle.observe_run(AGENT_ID).state == "ended"
    assert [entry["argv"] for entry in _read_log(log_path)] == [
        ["cloud", "get", RUN_ID, "--format", "json"],
        ["cloud", "list", "--format", "json"],
        ["cloud", "list", "--format", "json", "--cursor", "c2"],
    ]

    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    fail_lifecycle, fail_log, _home2 = _make_lifecycle(
        fail_dir, {"get": _raw(stderr="boom", exit_code=1), "list": _raw(stderr="boom", exit_code=1)}
    )
    assert fail_lifecycle.observe_run(AGENT_ID).state == "unknown"
    assert [entry["argv"] for entry in _read_log(fail_log)] == [
        ["cloud", "get", RUN_ID, "--format", "json"],
        ["cloud", "list", "--format", "json"],
    ]


@pytest.mark.parametrize("bad_cursor", ["\udfff", "\udc80"])
def test_unencodable_cursor_rejected_before_spawning_next_page(tmp_path: Path, bad_cursor: str) -> None:
    lifecycle, log_path, _home = _make_lifecycle(
        tmp_path,
        {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="completed")], bad_cursor))},
    )
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.state == "unknown"
    assert obs.reason == "malformed"
    assert [entry["argv"] for entry in _read_log(log_path)] == [
        ["cloud", "get", RUN_ID, "--format", "json"],
        ["cloud", "list", "--format", "json"],
    ]
    assert lifecycle.status(AGENT_ID) == "running"


def test_config_and_bound_run_reject_unencodable_strings(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        BoundRun(agent_id=AGENT_ID, run_id="run-\udfff", account=ACCOUNT)
    with pytest.raises(ValueError):
        GrokCliLifecycleConfig(cli_binary="grok-\udfff", home=tmp_path)
    with pytest.raises(ValueError):
        GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, extra_env={"SAFE_OPT": "bad-\udfff"})


def test_module_has_no_http_client_imports_and_is_unregistered() -> None:
    tree = ast.parse(Path("lib/qa_runners/grok_cli_lifecycle.py").read_text(encoding="utf-8"))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    assert imports.isdisjoint({"urllib", "http", "requests", "httpx", "aiohttp", "socket"})
    assert "grok_cli_lifecycle" not in registered()
    assert "grok" not in registered()
