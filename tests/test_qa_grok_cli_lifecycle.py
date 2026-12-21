from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import errno
import fcntl
import hashlib
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from lib.qa_runners import AgentInfo, LaunchFailed, RunnerOutage, registered
from lib.qa_runners import grok_cli_lifecycle as lifecycle
from lib.qa_runners.grok_cli_lifecycle import (
    AttendedStopReceipt,
    BoundRun,
    CapabilityAssessment,
    CliCapabilities,
    GrokCliLifecycle,
    GrokCliLifecycleConfig,
    MAX_STATE_BYTES,
    PersistedRunState,
    RequestedProfile,
    RunObservation,
    STATE_SCHEMA_VERSION,
    ServedAttribution,
    StopOutcome,
    _CONFLICTING_OBSERVATION_REASONS,
    _LoadedState,
    _OBSERVATION_REASONS,
    _REFUSAL_REASONS,
    _SHA256_HEX_PATTERN,
    _STOP_ACTIVE_REASONS,
    _STOP_REASONS,
    _UNKNOWN_OBSERVATION_REASONS,
    _deserialize_state,
    _parse_cloud_help,
    _publish_account,
    _serialize_state,
    _sha256_hex,
    assess_capability,
)

AGENT_ID = "agent-1"
RUN_ID = "run-123"
ACCOUNT = "personal-acct"


def _item(run_id: str = RUN_ID, account: str = ACCOUNT, status: str = "running", **extra: Any) -> dict[str, Any]:
    return {"id": run_id, "account": account, "status": status, **extra}


def _page(runs: list[dict[str, Any]], next_cursor: str | None = None) -> dict[str, Any]:
    return {"runs": runs, "next_cursor": next_cursor}


def _j(payload: Any, *, exit_code: int = 0, stderr: str = "") -> dict[str, Any]:
    return {"exit_code": exit_code, "stdout": json.dumps(payload), "stderr": stderr}


def _raw(stdout: str = "", *, stderr: str = "", exit_code: int = 0, sleep: float = 0.0, repeat: int = 1) -> dict[str, Any]:
    return {"exit_code": exit_code, "stdout": stdout, "stderr": stderr, "sleep": sleep, "repeat": repeat}


def _write_fake_grok(tmp_path: Path, scenario: dict[str, Any]) -> tuple[Path, Path]:
    scenario_path = tmp_path / "scenario.json"
    log_path = tmp_path / "invocations.jsonl"
    state_path = tmp_path / "state.json"
    cli_path = tmp_path / "fake-grok"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    script = f"""#!{sys.executable}
import fcntl, json, os, sys, time
from pathlib import Path

SCENARIO, LOG, STATE = Path({str(scenario_path)!r}), Path({str(log_path)!r}), Path({str(state_path)!r})
argv = sys.argv[1:]
entry = {{"argv": argv, "env_keys": sorted(os.environ), "home": os.environ.get("HOME")}}
lock_file = os.environ.get("GROK_TEST_LOCK_FILE")
if lock_file:
    with open(lock_file, "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            entry["lock_acquired"] = False
        else:
            entry["lock_acquired"] = True
            fcntl.flock(handle, fcntl.LOCK_UN)
with LOG.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(entry) + "\\n")
    handle.flush()

data = json.loads(SCENARIO.read_text(encoding="utf-8"))
if argv[:2] == ["cloud", "get"]:
    key = f"get:{{argv[2]}}" if len(argv) > 2 and f"get:{{argv[2]}}" in data else "get"
elif argv[:2] == ["cloud", "list"]:
    cursor = argv[argv.index("--cursor") + 1] if "--cursor" in argv else ""
    key = f"list:{{cursor}}" if cursor else "list"
elif argv == ["cloud", "--help"]:
    key = "help"
elif argv[:2] in (["cloud", "stop"], ["cloud", "cancel"]):
    key = f"{{argv[1]}}:{{argv[2]}}" if len(argv) > 2 and f"{{argv[1]}}:{{argv[2]}}" in data else argv[1]
else:
    key = "unknown"

resp = data.get(key, {{"exit_code": 2, "stdout": "", "stderr": f"unexpected key: {{key}}"}})
if isinstance(resp, list):
    counts = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {{}}
    index = counts.get(key, 0)
    counts[key] = index + 1
    STATE.write_text(json.dumps(counts), encoding="utf-8")
    resp = resp[min(index, len(resp) - 1)]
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
    scenario: dict[str, Any],
    *,
    bind: bool = True,
    timeout_seconds: float = 2.0,
    max_output_bytes: int = 4096,
    max_list_pages: int = 2,
    max_list_items: int = 20,
    confirm_polls: int = 1,
    extra_env: dict[str, str] | None = None,
    requested: RequestedProfile | None = None,
    cli_version: str = "unknown",
    account: str = ACCOUNT,
    work_root: Path | None = None,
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
        confirm_polls=confirm_polls,
        extra_env=extra_env or {},
        cli_version=cli_version,
        work_root=work_root,
    )
    lifecycle = GrokCliLifecycle(config)
    if bind:
        lifecycle.register_run(
            BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account=account, requested=requested or RequestedProfile())
        )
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
    assert obs.reason in _OBSERVATION_REASONS
    if obs.state in ("active", "ended"):
        assert obs.reason == "matched"
    elif obs.state == "conflicting":
        assert obs.reason in _CONFLICTING_OBSERVATION_REASONS
    else:
        assert obs.reason in _UNKNOWN_OBSERVATION_REASONS | {"unbound-run"}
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
        {"confirm_polls": 0}, {"confirm_polls": -1}, {"confirm_polls": True}, {"confirm_polls": 1.5},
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


GET_LIST_ONLY_HELP = """Usage: grok cloud [options] [command]

Manage cloud runs

Options:
  -h, --help         display help for command

Commands:
  send [options]     Send a message to a cloud agent
  list [options]     List cloud runs
  get <id>           Inspect one cloud run
  help [command]     display help for command
"""


def test_capability_get_list_only_refuses_unattended(tmp_path: Path) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, {"help": _raw(GET_LIST_ONLY_HELP)})

    caps = lifecycle.probe_capabilities()
    assert caps == CliCapabilities(cloud_get=True, cloud_list=True, stop_command=None, probe_error=None)

    assessment = assess_capability(caps)
    assert assessment == CapabilityAssessment(
        unattended_capable=False,
        can_observe=True,
        can_stop=False,
        stop_command=None,
        attended_stop_receipt_seen=False,
        refusal_reasons=("missing-remote-stop-command",),
    )
    assert set(assessment.refusal_reasons) <= _REFUSAL_REASONS
    assert [entry["argv"] for entry in _read_log(log_path)] == [["cloud", "--help"]]


def test_capability_refuses_even_with_attended_stop_receipt(tmp_path: Path) -> None:
    lifecycle, _log_path, _home = _make_lifecycle(tmp_path, {"help": _raw(GET_LIST_ONLY_HELP)})
    receipt = AttendedStopReceipt(run_id=RUN_ID, account=ACCOUNT, remote_terminal_confirmed=True)

    assessment = assess_capability(lifecycle.probe_capabilities(), attended_receipt=receipt)
    assert assessment.unattended_capable is False
    assert assessment.can_observe is True
    assert assessment.can_stop is False
    assert assessment.stop_command is None
    assert assessment.attended_stop_receipt_seen is True
    assert assessment.refusal_reasons == (
        "missing-remote-stop-command",
        "attended-receipt-not-unattended-capability",
    )
    assert set(assessment.refusal_reasons) <= _REFUSAL_REASONS


@pytest.mark.parametrize(
    "kwargs",
    [
        {"run_id": "", "account": ACCOUNT, "remote_terminal_confirmed": True},
        {"run_id": "-bad", "account": ACCOUNT, "remote_terminal_confirmed": True},
        {"run_id": RUN_ID, "account": "   ", "remote_terminal_confirmed": True},
        {"run_id": RUN_ID, "account": ACCOUNT, "remote_terminal_confirmed": "yes"},
    ],
)
def test_capability_attended_stop_receipt_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        AttendedStopReceipt(**kwargs)


@pytest.mark.parametrize("bind", [True, False], ids=["bound", "unbound"])
@pytest.mark.parametrize("with_receipt", [False, True], ids=["no-receipt", "with-receipt"])
def test_missing_stop_stop_raises_launch_failed(
    tmp_path: Path,
    bind: bool,
    with_receipt: bool,
) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, {"help": _raw(GET_LIST_ONLY_HELP)}, bind=bind)
    receipt = (
        AttendedStopReceipt(run_id=RUN_ID, account=ACCOUNT, remote_terminal_confirmed=True)
        if with_receipt
        else None
    )

    with pytest.raises(LaunchFailed) as exc_info:
        lifecycle.stop(AGENT_ID, attended_receipt=receipt)

    msg = str(exc_info.value)
    assert "unattended-stop-refused" in msg
    assert set(msg.removeprefix("unattended-stop-refused: ").split(", ")) <= _REFUSAL_REASONS
    assert "missing-remote-stop-command" in msg
    if with_receipt:
        assert "attended-receipt-not-unattended-capability" in msg
    else:
        assert "attended-receipt-not-unattended-capability" not in msg

    entries = _read_log(log_path)
    assert [entry["argv"] for entry in entries] == [["cloud", "--help"]]
    for entry in entries:
        for arg in entry["argv"]:
            lowered = arg.lower()
            assert all(forbidden not in lowered for forbidden in ("stop", "cancel", "kill", "send", RUN_ID.lower()))

    with pytest.raises(LaunchFailed):
        lifecycle.stop(AGENT_ID, attended_receipt=receipt)

    assert [entry["argv"] for entry in _read_log(log_path)] == [["cloud", "--help"], ["cloud", "--help"]]


def test_capability_prose_mentions_are_not_commands(tmp_path: Path) -> None:
    tricky_help = """Usage: grok cloud [options] [command]

Options:
  --api-key <key>    Do not use API key overrides
  --stop             Unrelated flag

Commands:
  get <id>           Get status (cannot stop or cancel remotely;
                     stop or cancel must use the hosted UI)
  list [options]     List cloud runs; cancel via web dashboard

  stop is only available in the hosted UI.
"""
    lifecycle, _log_path, _home = _make_lifecycle(tmp_path, {"help": _raw(tricky_help)})

    caps = lifecycle.probe_capabilities()
    assert caps == CliCapabilities(cloud_get=True, cloud_list=True, stop_command=None, probe_error=None)

    assessment = assess_capability(caps)
    assert assessment.unattended_capable is False
    assert assessment.stop_command is None
    assert assessment.refusal_reasons == ("missing-remote-stop-command",)


WRAPPED_PROSE_HELP_CASES: list[tuple[str, str, bool]] = [
    (
        "wrapped-stop-continuation",
        "Commands:\n  get     Inspect a run\n  list    List runs, including runs with a\n  stop request pending\n",
        True,
    ),
    (
        "wrapped-cancel-continuation",
        "Commands:\n  get     Inspect a run\n  list    List runs, including runs with a\n  cancel request pending\n",
        True,
    ),
    (
        "no-blank-line-prose-footer",
        (
            "Commands:\n"
            "  get <id>           Get status\n"
            "  list [options]     List cloud runs\n"
            "  stop is only available in the hosted UI.\n"
        ),
        True,
    ),
    (
        "wrapped-prose-with-double-space",
        "Commands:\n  get     Inspect a run\n  list    List runs, including runs with a\n  stop request.  Use the hosted UI.\n",
        True,
    ),
    (
        "wrapped-placeholder-then-prose",
        "Commands:\n  get <id>     Inspect a run\n  list         List runs (cannot\n  stop <id> remotely via CLI)\n",
        True,
    ),
    (
        "wrapped-trailing-bare-stop",
        "Commands:\n  get     Inspect a run\n  list    List runs that require a manual\n  stop\n",
        True,
    ),
    (
        "indented-descriptions-with-wrapped-stop",
        "Commands:\n  get\n    Inspect a run\n  list\n    List runs; cannot\n  stop\n",
        False,
    ),
]


@pytest.mark.parametrize(
    ("name", "help_text", "expected_can_observe"),
    WRAPPED_PROSE_HELP_CASES,
    ids=[row[0] for row in WRAPPED_PROSE_HELP_CASES],
)
def test_capability_wrapped_prose_refuses_even_with_receipt(
    tmp_path: Path,
    name: str,
    help_text: str,
    expected_can_observe: bool,
) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, {"help": _raw(help_text)})
    receipt = AttendedStopReceipt(run_id=RUN_ID, account=ACCOUNT, remote_terminal_confirmed=True)

    caps = lifecycle.probe_capabilities()
    assert caps.stop_command is None
    assert caps.cloud_get is expected_can_observe
    assert caps.cloud_list is expected_can_observe

    assessment = assess_capability(caps, attended_receipt=receipt)
    assert assessment.unattended_capable is False
    assert assessment.can_observe is expected_can_observe
    assert assessment.can_stop is False
    assert assessment.stop_command is None
    assert "missing-remote-stop-command" in assessment.refusal_reasons
    assert "attended-receipt-not-unattended-capability" in assessment.refusal_reasons

    with pytest.raises(LaunchFailed) as exc_info:
        lifecycle.stop(AGENT_ID, attended_receipt=receipt)
    assert "unattended-stop-refused" in str(exc_info.value)
    assert [entry["argv"] for entry in _read_log(log_path)] == [["cloud", "--help"], ["cloud", "--help"]]


PROBE_FAILURE_CASES: list[tuple[str, dict[str, Any], dict[str, Any], tuple[str, ...]]] = [
    (
        "auth-failure",
        {"help": _raw(stdout="HELP_SENTINEL_1234", stderr="not logged in SECRET_SENTINEL_5678", exit_code=1)},
        {},
        ("probe-auth-failed",),
    ),
    (
        "cli-failed",
        {"help": _raw(stdout="HELP_SENTINEL_1234", stderr="boom SECRET_SENTINEL_5678", exit_code=2)},
        {},
        ("probe-cli-failed",),
    ),
    (
        "timeout",
        {"help": _raw(stdout="HELP_SENTINEL_1234", stderr="SECRET_SENTINEL_5678", sleep=1.5)},
        {"timeout_seconds": 0.15},
        ("probe-timeout",),
    ),
    (
        "oversize",
        {"help": _raw(stdout="HELP_SENTINEL_1234" * 64, repeat=20)},
        {"max_output_bytes": 128},
        ("probe-oversize",),
    ),
    (
        "empty-output",
        {"help": _raw("")},
        {},
        ("missing-cloud-get", "missing-cloud-list", "missing-remote-stop-command"),
    ),
    (
        "non-commands-format",
        {"help": _raw("Usage: grok cloud {get,list,stop}\nHELP_SENTINEL_1234\nstop cancel get list\n")},
        {},
        ("missing-cloud-get", "missing-cloud-list", "missing-remote-stop-command"),
    ),
]


@pytest.mark.parametrize(
    ("name", "scenario", "overrides", "expected_codes"),
    PROBE_FAILURE_CASES,
    ids=[row[0] for row in PROBE_FAILURE_CASES],
)
def test_missing_stop_probe_failure_fails_closed_without_retry(
    tmp_path: Path,
    name: str,
    scenario: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    expected_codes: tuple[str, ...],
) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, scenario, **overrides)

    with pytest.raises(LaunchFailed) as exc_info:
        lifecycle.stop(AGENT_ID)

    msg = str(exc_info.value)
    assert "unattended-stop-refused" in msg
    assert set(msg.removeprefix("unattended-stop-refused: ").split(", ")) <= _REFUSAL_REASONS
    for code in expected_codes:
        assert code in msg
    assert "HELP_SENTINEL_1234" not in msg
    assert "SECRET_SENTINEL_5678" not in msg
    assert [entry["argv"] for entry in _read_log(log_path)] == [["cloud", "--help"]]


def test_missing_stop_never_uses_api_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XAI_API_KEY", "xai-ambient-secret")
    monkeypatch.setenv("GROK_API_KEY", "grok-ambient-secret")

    lifecycle, log_path, home = _make_lifecycle(tmp_path, {"help": _raw(GET_LIST_ONLY_HELP)})
    with pytest.raises(LaunchFailed):
        lifecycle.stop(AGENT_ID)

    entries = _read_log(log_path)
    assert len(entries) == 1
    assert entries[0]["argv"] == ["cloud", "--help"]
    assert "XAI_API_KEY" not in entries[0]["env_keys"]
    assert "GROK_API_KEY" not in entries[0]["env_keys"]
    assert entries[0]["home"] == str(home)

    override_dir = tmp_path / "override"
    override_dir.mkdir()
    cli_path, override_log = _write_fake_grok(override_dir, {"help": _raw(GET_LIST_ONLY_HELP)})
    for key in ("XAI_API_KEY", "GROK_API_KEY"):
        with pytest.raises(ValueError):
            GrokCliLifecycleConfig(
                cli_binary=str(cli_path),
                home=override_dir,
                extra_env={key: "override-secret"},
            )
    assert _read_log(override_log) == []


def test_assess_reports_advertised_stop_command() -> None:
    stop_help = """Usage: grok cloud [command]

Commands:
  get <id>     Inspect a run
  list         List runs
  stop <id>    Stop a run
"""
    caps = _parse_cloud_help(stop_help)
    assert caps == CliCapabilities(
        cloud_get=True,
        cloud_list=True,
        stop_command=("cloud", "stop"),
        probe_error=None,
    )
    assessment = assess_capability(caps)
    assert assessment == CapabilityAssessment(
        unattended_capable=True,
        can_observe=True,
        can_stop=True,
        stop_command=("cloud", "stop"),
        attended_stop_receipt_seen=False,
        refusal_reasons=(),
    )

    cancel_help = """Subcommands:
  get     Inspect a run
  list    List runs
  cancel  Cancel a run
"""
    cancel_caps = _parse_cloud_help(cancel_help)
    assert cancel_caps.stop_command == ("cloud", "cancel")
    assert assess_capability(cancel_caps).unattended_capable is True

    for nearby_help, expected_stop in (
        ("Commands:\n  get <id>  Inspect\n  list  List\n  stop [options] <id>  Stop a run\n", ("cloud", "stop")),
        ("Commands:\n  get\tInspect\n  list\tList\n  cancel\tCancel a run\n", ("cloud", "cancel")),
        ("Commands:\n  get\n  list\n  stop\n", ("cloud", "stop")),
    ):
        nearby_caps = _parse_cloud_help(nearby_help)
        assert nearby_caps == CliCapabilities(
            cloud_get=True,
            cloud_list=True,
            stop_command=expected_stop,
            probe_error=None,
        )
        assert assess_capability(nearby_caps).unattended_capable is True




STOP_HELP = "Commands:\n  get <id>     Inspect a run\n  list         List runs\n  stop <id>    Stop a run\n"
CANCEL_HELP = "Commands:\n  get <id>     Inspect a run\n  list         List runs\n  cancel <id>  Cancel a run\n"


def _obs(status: str) -> dict[str, Any]:
    return {"get": _j(_item(status=status)), "list": _j(_page([_item(status=status)]))}


ACTIVE = _obs("running")
ENDED = _obs("completed")
ACK = _j({"id": RUN_ID, "account": ACCOUNT, "acknowledged": True})


def _stop_scenario(observations: list[dict[str, Any]], stop: Any = ACK, *, verb: str = "stop") -> dict[str, Any]:
    return {
        "help": _raw(STOP_HELP if verb == "stop" else CANCEL_HELP),
        "get": [o["get"] for o in observations],
        "list": [o["list"] for o in observations],
        verb: stop,
    }


def _argvs(log_path: Path) -> list[list[str]]:
    return [entry["argv"] for entry in _read_log(log_path)]


def _stop_calls(log_path: Path) -> int:
    return sum(1 for argv in _argvs(log_path) if argv[:2] in (["cloud", "stop"], ["cloud", "cancel"]))


def _observe_argvs() -> list[list[str]]:
    return [["cloud", "get", RUN_ID, "--format", "json"], ["cloud", "list", "--format", "json"]]


@pytest.mark.parametrize("verb", ["stop", "cancel"])
def test_stop_supported_command_then_independent_terminal_confirmation(tmp_path: Path, verb: str) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, _stop_scenario([ACTIVE, ENDED], verb=verb))

    outcome = lifecycle.stop_run(AGENT_ID)

    assert (outcome.status, outcome.confirmed, outcome.acknowledged, outcome.stop_invoked) == (
        "confirmed", True, True, True,
    )
    assert outcome.reason in _STOP_REASONS
    assert outcome.observation is not None and outcome.observation.state == "ended"
    assert _argvs(log_path) == [
        ["cloud", "--help"],
        *_observe_argvs(),
        ["cloud", verb, RUN_ID, "--format", "json"],
        *_observe_argvs(),
    ]

    second_dir = tmp_path / "via-stop"
    second_dir.mkdir()
    runner, second_log, _ = _make_lifecycle(second_dir, _stop_scenario([ACTIVE, ENDED], verb=verb))
    assert runner.stop(AGENT_ID) is None
    assert _stop_calls(second_log) == 1


def test_stop_bounded_confirmation_polls_converge_or_stay_unconfirmed(tmp_path: Path) -> None:
    lifecycle, log_path, _home = _make_lifecycle(
        tmp_path, _stop_scenario([ACTIVE, ACTIVE, ENDED, ACTIVE]), confirm_polls=3
    )
    outcome = lifecycle.stop_run(AGENT_ID)
    assert outcome.status == "confirmed"
    assert _stop_calls(log_path) == 1
    assert sum(1 for argv in _argvs(log_path) if argv[:2] == ["cloud", "get"]) == 3

    exhaust_dir = tmp_path / "exhaust"
    exhaust_dir.mkdir()
    exhaust, exhaust_log, _ = _make_lifecycle(exhaust_dir, _stop_scenario([ACTIVE]), confirm_polls=2)
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: acknowledged-still-active$"):
        exhaust.stop(AGENT_ID)
    assert _stop_calls(exhaust_log) == 1
    assert sum(1 for argv in _argvs(exhaust_log) if argv[:2] == ["cloud", "get"]) == 3


ACK_ONLY_STOP_RESPONSES: list[tuple[str, dict[str, Any], bool, str]] = [
    ("local-exit-zero-empty", _raw(""), False, "local-exit-still-active"),
    ("explicit-ack", ACK, True, "acknowledged-still-active"),
    ("ack-status-stopped", _j({"id": RUN_ID, "account": ACCOUNT, "status": "stopped"}), True, "acknowledged-still-active"),
]

POST_STOP_NOT_ENDED: list[tuple[str, dict[str, Any], str | None]] = [
    ("active", ACTIVE, None),
    ("no-remote-evidence", {"get": _raw(""), "list": _raw("")}, "no-remote-evidence"),
    ("timeout", {"get": _raw(json.dumps(_item(status="completed")), sleep=1.5), "list": _j(_page([]))}, "timeout"),
    ("list-truncated", {"get": _j(_item(status="completed")), "list": _j(_page([_item(run_id="o1")], "p2")), "list:p2": _j(_page([_item(run_id="o2")], "p3"))}, "list-truncated"),
    ("malformed", {"get": _raw("{bad"), "list": _j(_page([_item(status="completed")]))}, "malformed"),
    ("not-listed", {"get": _j(_item(status="completed")), "list": _j(_page([]))}, "not-listed"),
    ("get-list-disagree", {"get": _j(_item(status="completed")), "list": _j(_page([_item(status="running")]))}, "get-list-disagree"),
    ("account-mismatch", {"get": _j(_item(account="other", status="completed")), "list": _j(_page([_item(status="completed")]))}, "account-mismatch"),
]


@pytest.mark.parametrize(
    ("stop_name", "stop_resp", "acknowledged", "active_reason"),
    ACK_ONLY_STOP_RESPONSES,
    ids=[row[0] for row in ACK_ONLY_STOP_RESPONSES],
)
@pytest.mark.parametrize(
    ("post_name", "post", "post_reason"),
    POST_STOP_NOT_ENDED,
    ids=[row[0] for row in POST_STOP_NOT_ENDED],
)
def test_stop_ack_or_local_exit_alone_stays_unconfirmed(
    tmp_path: Path,
    stop_name: str,
    stop_resp: dict[str, Any],
    acknowledged: bool,
    active_reason: str,
    post_name: str,
    post: dict[str, Any],
    post_reason: str | None,
) -> None:
    scenario = _stop_scenario([ACTIVE, post], stop_resp)
    if "list:p2" in post:
        scenario["list:p2"] = post["list:p2"]
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, scenario, timeout_seconds=1.0)

    outcome = lifecycle.stop_run(AGENT_ID)
    expected_reason = post_reason or active_reason
    assert (outcome.status, outcome.confirmed, outcome.acknowledged, outcome.reason, outcome.stop_invoked) == (
        "unconfirmed", False, acknowledged, expected_reason, True,
    )
    assert outcome.reason in _STOP_REASONS
    if post_reason is None:
        assert outcome.reason in _STOP_ACTIVE_REASONS
    else:
        assert outcome.reason in _OBSERVATION_REASONS
    assert _stop_calls(log_path) == 1


def test_stop_ack_alone_raises_runner_outage_from_stop(tmp_path: Path) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, _stop_scenario([ACTIVE], _raw("")))
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: local-exit-still-active$"):
        lifecycle.stop(AGENT_ID)
    assert _stop_calls(log_path) == 1


STOP_COMMAND_FAILURES: list[tuple[str, dict[str, Any], str]] = [
    ("non-zero-exit", _raw(stderr="boom", exit_code=1), "stop-cli-failed-still-active"),
    ("timeout", _raw(json.dumps({"id": RUN_ID, "account": ACCOUNT, "acknowledged": True}), sleep=1.5), "stop-timeout-still-active"),
    ("oversize", _raw("x" * 1024, repeat=10), "stop-oversize-still-active"),
    ("auth-failed", _raw(stderr="HTTP 401 Unauthorized", exit_code=1), "stop-auth-failed-still-active"),
    ("malformed-json", _raw("{nope"), "stop-malformed-still-active"),
    ("duplicate-key-json", _raw('{"id":"run-123","account":"personal-acct","acknowledged":false,"acknowledged":true}'), "stop-malformed-still-active"),
    ("non-object-json", _j([RUN_ID]), "stop-malformed-still-active"),
    ("mismatched-id", _j({"id": "other-run", "account": ACCOUNT, "acknowledged": True}), "stop-mismatched-ack-still-active"),
    ("mismatched-account", _j({"id": RUN_ID, "account": "other", "acknowledged": True}), "stop-mismatched-ack-still-active"),
    ("acknowledged-false", _j({"id": RUN_ID, "account": ACCOUNT, "acknowledged": False, "status": "stopped"}), "stop-not-acknowledged-still-active"),
    ("unrecognized-ack-status", _j({"id": RUN_ID, "account": ACCOUNT, "status": "queued"}), "stop-not-acknowledged-still-active"),
]


@pytest.mark.parametrize(
    ("name", "stop_resp", "expected_reason"),
    STOP_COMMAND_FAILURES,
    ids=[row[0] for row in STOP_COMMAND_FAILURES],
)
def test_stop_command_failure_unconfirmed_unless_remote_ends(
    tmp_path: Path, name: str, stop_resp: dict[str, Any], expected_reason: str
) -> None:
    lifecycle, log_path, _home = _make_lifecycle(
        tmp_path, _stop_scenario([ACTIVE], stop_resp), timeout_seconds=0.5, max_output_bytes=512
    )
    with pytest.raises(RunnerOutage, match=f"^stop-unconfirmed: {expected_reason}$") as exc_info:
        lifecycle.stop(AGENT_ID)
    emitted_reason = str(exc_info.value).removeprefix("stop-unconfirmed: ")
    assert emitted_reason in _STOP_ACTIVE_REASONS
    assert emitted_reason in _STOP_REASONS
    assert _stop_calls(log_path) == 1

    ended_dir = tmp_path / "ended"
    ended_dir.mkdir()
    ended, ended_log, _ = _make_lifecycle(
        ended_dir, _stop_scenario([ACTIVE, ENDED], stop_resp), timeout_seconds=0.5, max_output_bytes=512
    )
    outcome = ended.stop_run(AGENT_ID)
    assert (outcome.status, outcome.confirmed, outcome.acknowledged) == ("confirmed", True, False)
    assert outcome.reason in _STOP_REASONS
    assert _stop_calls(ended_log) == 1


@pytest.mark.parametrize("status", sorted(["completed", "stopped", "cancelled", "failed"]))
def test_stop_already_ended_run_is_idempotent_without_stop_command(tmp_path: Path, status: str) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, _stop_scenario([_obs(status)]))

    outcome = lifecycle.stop_run(AGENT_ID)
    assert (outcome.status, outcome.confirmed, outcome.acknowledged, outcome.stop_invoked) == (
        "already-ended", True, False, False,
    )
    assert outcome.reason in _STOP_REASONS
    assert outcome.observation is not None and outcome.observation.remote_status == status
    assert lifecycle.stop(AGENT_ID) is None
    assert _stop_calls(log_path) == 0


def test_stop_repeated_after_confirmed_skips_stop_command(tmp_path: Path) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, _stop_scenario([ACTIVE, ENDED]))
    assert lifecycle.stop_run(AGENT_ID).status == "confirmed"
    second = lifecycle.stop_run(AGENT_ID)
    assert (second.status, second.stop_invoked) == ("already-ended", False)
    assert lifecycle.stop(AGENT_ID) is None
    assert _stop_calls(log_path) == 1


def test_stop_repeated_after_unconfirmed_sees_remote_end(tmp_path: Path) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, _stop_scenario([ACTIVE, ACTIVE, ENDED]))
    with pytest.raises(RunnerOutage):
        lifecycle.stop(AGENT_ID)
    second = lifecycle.stop_run(AGENT_ID)
    assert (second.status, second.confirmed, second.stop_invoked) == ("already-ended", True, False)
    assert lifecycle.stop(AGENT_ID) is None
    assert _stop_calls(log_path) == 1


def test_stop_repeated_while_still_active_issues_one_stop_per_call(tmp_path: Path) -> None:
    lifecycle, log_path, _home = _make_lifecycle(
        tmp_path, _stop_scenario([ACTIVE, ACTIVE, ACTIVE, ENDED], [_raw(""), ACK])
    )
    first = lifecycle.stop_run(AGENT_ID)
    assert (first.status, first.reason) == ("unconfirmed", "local-exit-still-active")
    assert _stop_calls(log_path) == 1

    second = lifecycle.stop_run(AGENT_ID)
    assert (second.status, second.confirmed, second.acknowledged) == ("confirmed", True, True)
    assert _stop_calls(log_path) == 2


PRECHECK_FAIL_CLOSED: list[tuple[str, dict[str, Any], dict[str, Any], str]] = [
    ("unbound-run", ACTIVE, {"bind": False}, "unbound-run"),
    ("account-mismatch", {"get": _j(_item(account="other")), "list": _j(_page([_item()]))}, {}, "account-mismatch"),
    ("duplicate-attempts", {"get": _j(_item()), "list": _j(_page([_item(), _item()]))}, {}, "duplicate-attempts"),
    ("get-list-disagree", {"get": _j(_item(status="completed")), "list": _j(_page([_item()]))}, {}, "get-list-disagree"),
    ("auth-failed", {"get": _raw(stderr="not logged in", exit_code=1), "list": _raw(stderr="not logged in", exit_code=1)}, {}, "auth-failed"),
]


@pytest.mark.parametrize(
    ("name", "pre", "overrides", "expected_reason"),
    PRECHECK_FAIL_CLOSED,
    ids=[row[0] for row in PRECHECK_FAIL_CLOSED],
)
def test_stop_precheck_fails_closed_without_stop_command(
    tmp_path: Path, name: str, pre: dict[str, Any], overrides: dict[str, Any], expected_reason: str
) -> None:
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, _stop_scenario([pre]), **overrides)
    outcome = lifecycle.stop_run(AGENT_ID)
    assert (outcome.status, outcome.confirmed, outcome.reason, outcome.stop_invoked) == (
        "unconfirmed", False, expected_reason, False,
    )
    assert outcome.reason in _STOP_REASONS
    assert outcome.reason in _OBSERVATION_REASONS
    with pytest.raises(RunnerOutage, match=f"^stop-unconfirmed: {expected_reason}$"):
        lifecycle.stop(AGENT_ID)
    assert _stop_calls(log_path) == 0


def test_stop_strips_ambient_keys_and_never_leaks_raw_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "sentinel-secret-value-do-not-leak"
    monkeypatch.setenv("XAI_API_KEY", sentinel)
    monkeypatch.setenv("GROK_API_KEY", sentinel)
    stop_resp = _raw(f"RAW_STDOUT_MARKER {sentinel}", stderr=f"RAW_STDERR_MARKER {sentinel}", exit_code=1)
    lifecycle, log_path, home = _make_lifecycle(tmp_path, _stop_scenario([ACTIVE], stop_resp))

    outcome = lifecycle.stop_run(AGENT_ID)
    with pytest.raises(RunnerOutage) as exc_info:
        lifecycle.stop(AGENT_ID)
    for forbidden in (sentinel, "RAW_STDOUT_MARKER", "RAW_STDERR_MARKER"):
        assert forbidden not in repr(outcome)
        assert forbidden not in str(exc_info.value)

    stop_entries = [entry for entry in _read_log(log_path) if entry["argv"][:2] == ["cloud", "stop"]]
    assert len(stop_entries) == 2
    for entry in stop_entries:
        assert "XAI_API_KEY" not in entry["env_keys"]
        assert "GROK_API_KEY" not in entry["env_keys"]
        assert entry["home"] == str(home)


REQUESTED = RequestedProfile(model="grok-4.7", effort="high")
SERVED_GROK_HIGH = {"served_model": "grok-4.7", "served_effort": "high"}


def _labelled(status: str, get_extra: dict[str, Any], list_extra: dict[str, Any]) -> dict[str, Any]:
    return {"get": _j(_item(status=status, **get_extra)), "list": _j(_page([_item(status=status, **list_extra)]))}


ATTRIBUTION_CASES: list[tuple[str, dict[str, Any], dict[str, Any], ServedAttribution]] = [
    ("same-as-requested", SERVED_GROK_HIGH, SERVED_GROK_HIGH, ServedAttribution("grok-4.7", "high", "observed", "observed")),
    ("substituted", {"served_model": "claude-opus-5-5", "served_effort": "medium"}, {}, ServedAttribution("claude-opus-5-5", "medium", "observed", "observed")),
    ("bare-model-without-effort", {"served_model": "grok-4.7"}, {"served_model": "grok-4.7"}, ServedAttribution("grok-4.7", None, "observed", "unknown")),
    ("suffixed-model-effort-not-inferred", {"served_model": "grok-4.7-xhigh"}, {}, ServedAttribution("grok-4.7-xhigh", None, "observed", "unknown")),
    ("effort-only", {}, {"served_effort": "low"}, ServedAttribution(None, "low", "unknown", "observed")),
    ("requested-echo-and-bare-keys-ignored", {"requested_model": "grok-4.7", "requested_effort": "high", "model": "grok-4.7", "effort": "high"}, {"model": "grok-4.7"}, ServedAttribution()),
    ("nothing-reported", {}, {}, ServedAttribution()),
    ("model-conflict-taints-effort", SERVED_GROK_HIGH, {"served_model": "grok-3", "served_effort": "high"}, ServedAttribution(None, None, "conflicting", "conflicting")),
    ("effort-conflict", SERVED_GROK_HIGH, {"served_model": "grok-4.7", "served_effort": "low"}, ServedAttribution("grok-4.7", None, "observed", "conflicting")),
    ("one-side-rejected-conflicts", SERVED_GROK_HIGH, {"served_model": "grok-4.7 ", "served_effort": "turbo"}, ServedAttribution(None, None, "conflicting", "conflicting")),
    ("rejected-alone-is-unknown", {"served_model": "mystery-model", "served_effort": "HIGH"}, {}, ServedAttribution()),
]


@pytest.mark.parametrize("status", ["running", "completed"])
@pytest.mark.parametrize(
    ("get_extra", "list_extra", "expected"),
    [row[1:] for row in ATTRIBUTION_CASES],
    ids=[row[0] for row in ATTRIBUTION_CASES],
)
def test_attribution_keeps_requested_and_served_separate(
    tmp_path: Path, status: str, get_extra: dict[str, Any], list_extra: dict[str, Any], expected: ServedAttribution
) -> None:
    lifecycle, _log, _home = _make_lifecycle(tmp_path, _labelled(status, get_extra, list_extra), requested=REQUESTED)
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.reason == "matched"
    assert obs.requested == REQUESTED
    assert obs.served == expected


def test_attribution_uses_list_record_alone_when_get_fails(tmp_path: Path) -> None:
    scenario = {"get": _raw(stderr="temporary error", exit_code=1), "list": _j(_page([_item(**SERVED_GROK_HIGH)]))}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario)
    obs = lifecycle.observe_run(AGENT_ID)
    assert (obs.state, obs.served) == ("active", ServedAttribution("grok-4.7", "high", "observed", "observed"))
    assert obs.requested == RequestedProfile()


@pytest.mark.parametrize("status", ["running", "completed"])
@pytest.mark.parametrize(
    ("get_value", "list_value", "expected"),
    [
        (None, None, "unknown"),
        ("observed", None, "observed"),
        ("observed", "observed", "observed"),
        ("observed", "unknown", "unknown"),
        ("unknown", None, "unknown"),
        (True, None, "unknown"),
        ("yes", None, "unknown"),
    ],
)
def test_evidence_is_observed_only_when_reported(
    tmp_path: Path, status: str, get_value: Any, list_value: Any, expected: str
) -> None:
    def extra(value: Any) -> dict[str, Any]:
        return {} if value is None else {"activity_evidence": value, "execution_evidence": value}

    lifecycle, _log, _home = _make_lifecycle(tmp_path, _labelled(status, extra(get_value), extra(list_value)))
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.reason == "matched"
    assert (obs.activity_evidence, obs.execution_evidence) == (expected, expected)


FULL_LABELS = {
    **SERVED_GROK_HIGH,
    "activity_evidence": "observed",
    "execution_evidence": "observed",
    "machine": "gce-runner-1",
    "cli_version": "1.4.0",
}


@pytest.mark.parametrize(
    "scenario",
    [
        {"get": _j(_item(account="wrong-acct", **FULL_LABELS)), "list": _j(_page([_item(**FULL_LABELS)]))},
        {"get": _j(_item(**FULL_LABELS)), "list": _j(_page([_item(account="wrong-acct", **FULL_LABELS)]))},
        {"get": _j(_item(**FULL_LABELS)), "list": _j(_page([_item(**FULL_LABELS), _item(**FULL_LABELS)]))},
        {"get": _j(_item(status="completed", **FULL_LABELS)), "list": _j(_page([_item(**FULL_LABELS)]))},
        {"get": _j(_item(status="paused", **FULL_LABELS)), "list": _j(_page([_item(status="paused", **FULL_LABELS)]))},
        {"get": _j(_item(run_id="other", **FULL_LABELS)), "list": _j(_page([_item(status="completed", **FULL_LABELS)]))},
        {"get": _j(_item(status="completed", **FULL_LABELS)), "list": _j(_page([]))},
    ],
    ids=["account-mismatch-get", "account-mismatch-list", "duplicates", "get-list-disagree", "unrecognized", "malformed-get", "not-listed"],
)
def test_unmatched_records_carry_no_attribution(tmp_path: Path, scenario: dict[str, Any]) -> None:
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario, requested=REQUESTED)
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.reason != "matched"
    assert obs.requested == REQUESTED
    assert (obs.served, obs.activity_evidence, obs.execution_evidence, obs.machine, obs.cli_version) == (
        ServedAttribution(), "unknown", "unknown", "unknown", "unknown"
    )
    assert lifecycle.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")


SENTINEL = "zq9sentinel"
HOSTILE_VALUES: list[Any] = [
    f"sk-ant-{SENTINEL}abcdefghijklmnopqrstuvwxyz0123",
    f"ghp_{SENTINEL}abcdefghijklmnopqrstuvwxyz0",
    f"{SENTINEL}0123456789abcdef0123456789abcdef",
    f"grok-{SENTINEL}0123456789abcdef0123456789abcdef",
    f"https://evil.example/{SENTINEL}",
    f"{SENTINEL}@example.com",
    f"grok-{SENTINEL}" + "a" * 80,
    f"{SENTINEL}" + "a" * 80,
    f"grok-{SENTINEL}\nline",
    f"<b>{SENTINEL}</b>",
    f"grok-{SENTINEL}\udc80",
    f"grok-{SENTINEL}-token",
    f"{SENTINEL}-secret",
    {"value": SENTINEL},
    [SENTINEL],
]
LABEL_KEYS = ("served_model", "served_effort", "activity_evidence", "execution_evidence", "machine", "cli_version")


@pytest.mark.parametrize("hostile", HOSTILE_VALUES, ids=[f"hostile-{i}" for i in range(len(HOSTILE_VALUES))])
def test_hostile_values_never_reach_observation_describe_or_errors(tmp_path: Path, hostile: Any) -> None:
    extra = {
        **{key: hostile for key in LABEL_KEYS},
        "model": f"grok-{SENTINEL}",
        "requested_model": f"grok-{SENTINEL}",
        f"{SENTINEL}_extra": SENTINEL,
    }
    observation = {"get": _j(_item(**extra)), "list": _j(_page([_item(**extra)]))}
    scenario = _stop_scenario([observation], _raw(f"{SENTINEL} stdout", stderr=f"{SENTINEL} stderr", exit_code=1))
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario)

    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.reason == "matched"
    assert (obs.served, obs.activity_evidence, obs.machine, obs.cli_version) == (
        ServedAttribution(), "unknown", "unknown", "unknown"
    )
    outcome = lifecycle.stop_run(AGENT_ID)
    with pytest.raises(RunnerOutage) as exc_info:
        lifecycle.stop(AGENT_ID)
    for published in (repr(obs), repr(lifecycle.describe(AGENT_ID)), repr(outcome), str(exc_info.value)):
        assert SENTINEL not in published

    if isinstance(hostile, str):
        for kwargs in ({"model": hostile}, {"effort": hostile}):
            with pytest.raises(ValueError) as profile_error:
                RequestedProfile(**kwargs)
            assert SENTINEL not in str(profile_error.value)
        with pytest.raises(ValueError) as config_error:
            GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, cli_version=hostile)
        assert SENTINEL not in str(config_error.value)


@pytest.mark.parametrize("bad_run_id", ["-run", "run 1", "run/1", "a" * 129, "", "run\n1", "рun"])
def test_bound_identity_is_bounded_and_account_is_redacted(tmp_path: Path, bad_run_id: str) -> None:
    with pytest.raises(ValueError):
        BoundRun(agent_id=AGENT_ID, run_id=bad_run_id, account=ACCOUNT)
    with pytest.raises(ValueError):
        BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account="a" * 129)
    BoundRun(agent_id=AGENT_ID, run_id="a" * 128, account="a" * 128)

    email = f"{SENTINEL}@example.com"
    scenario = {"get": _j(_item(account=email)), "list": _j(_page([_item(account=email)]))}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario, account=email)
    obs = lifecycle.observe_run(AGENT_ID)
    assert (obs.state, obs.reason, obs.run_id) == ("active", "matched", RUN_ID)
    assert SENTINEL not in repr(obs)


def test_describe_reports_last_matched_run_without_spawning(tmp_path: Path) -> None:
    labelled = {"get": _j(_item(machine="gce-runner-1", cli_version="2.0.1")), "list": _j(_page([_item(machine="gce-runner-1")]))}
    failed = {"get": _raw(stderr="boom", exit_code=1), "list": _raw(stderr="boom", exit_code=1)}
    unlabelled = _obs("running")
    scenario = {key: [labelled[key], failed[key], unlabelled[key]] for key in ("get", "list")}
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, scenario, cli_version="1.9.0")

    assert lifecycle.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-1.9.0")
    assert lifecycle.describe("never-bound") == AgentInfo("unknown", "grok-cli-1.9.0")
    assert _read_log(log_path) == []

    first = lifecycle.observe_run(AGENT_ID)
    assert (first.machine, first.cli_version) == ("gce-runner-1", "2.0.1")
    calls = len(_read_log(log_path))
    assert lifecycle.describe(AGENT_ID) == AgentInfo("gce-runner-1", "grok-cli-2.0.1")
    assert len(_read_log(log_path)) == calls

    assert lifecycle.observe_run(AGENT_ID).reason == "cli-failed"
    assert lifecycle.describe(AGENT_ID) == AgentInfo("gce-runner-1", "grok-cli-2.0.1")

    lifecycle.register_run(BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account=ACCOUNT))
    assert lifecycle.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-1.9.0")

    assert lifecycle.observe_run(AGENT_ID).reason == "matched"
    assert lifecycle.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-1.9.0")


def test_default_describe_version_is_unknown(tmp_path: Path) -> None:
    lifecycle, _log, _home = _make_lifecycle(tmp_path, {}, bind=False)
    assert lifecycle.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")


XAI_KEY = "xai-" + "A" * 24
UUID_RUN_ID = "123e4567-e89b-12d3-a456-426614174000"


@pytest.mark.parametrize("run_id", ["session:example", "ghp_" + "a" * 24, XAI_KEY])
def test_published_run_id_is_redacted_but_cli_uses_exact_id(tmp_path: Path, run_id: str) -> None:
    scenario = _stop_scenario([{"get": _j(_item(run_id=run_id, status="completed")), "list": _j(_page([_item(run_id=run_id, status="completed")]))}])
    lifecycle, log_path, _home = _make_lifecycle(tmp_path, scenario, bind=False)
    lifecycle.register_run(BoundRun(agent_id=AGENT_ID, run_id=run_id, account=ACCOUNT))

    outcome = lifecycle.stop_run(AGENT_ID)
    assert outcome.status == "already-ended"
    assert outcome.observation is not None and outcome.observation.reason == "matched"
    assert ["cloud", "get", run_id, "--format", "json"] in _argvs(log_path)
    for published in (outcome.observation.run_id, repr(outcome), repr(lifecycle.describe(AGENT_ID))):
        assert run_id not in published


@pytest.mark.parametrize("run_id", [RUN_ID, UUID_RUN_ID, UUID_RUN_ID.upper()])
def test_ordinary_and_uuid_run_ids_stay_published(tmp_path: Path, run_id: str) -> None:
    scenario = {"get": _j(_item(run_id=run_id)), "list": _j(_page([_item(run_id=run_id)]))}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario, bind=False)
    lifecycle.register_run(BoundRun(agent_id=AGENT_ID, run_id=run_id, account=ACCOUNT))
    assert lifecycle.observe_run(AGENT_ID).run_id == run_id


def test_provider_key_labels_never_reach_observation_or_describe(tmp_path: Path) -> None:
    labels = {"machine": XAI_KEY, "cli_version": XAI_KEY, "served_model": "grok-" + XAI_KEY}
    scenario = {"get": _j(_item(account=XAI_KEY, **labels)), "list": _j(_page([_item(account=XAI_KEY, **labels)]))}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario, account=XAI_KEY)
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.reason == "matched"
    assert (obs.machine, obs.cli_version, obs.served.model) == ("unknown", "unknown", None)
    for published in (repr(obs), repr(lifecycle.describe(AGENT_ID))):
        assert XAI_KEY not in published
    with pytest.raises(ValueError):
        GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, cli_version=XAI_KEY)


@pytest.mark.parametrize("served_model", ["grok-auto", "grok-latest", "grok-unknown", "grok-default", "grok", "claude-auto"])
def test_unresolved_served_model_is_unknown(tmp_path: Path, served_model: str) -> None:
    labels = {"served_model": served_model}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, _labelled("running", labels, labels))
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.reason == "matched"
    assert (obs.served.model, obs.served.model_status) == (None, "unknown")
    with pytest.raises(ValueError):
        RequestedProfile(model=served_model)


@pytest.mark.parametrize("model", ["grok-4_7", "grok-4.7", "grok-code-fast-1", "claude-opus-5-5"])
def test_resolved_model_slugs_are_requested_and_observed(tmp_path: Path, model: str) -> None:
    labels = {"served_model": model}
    requested = RequestedProfile(model=model, effort="high")
    lifecycle, _log, _home = _make_lifecycle(tmp_path, _labelled("running", labels, labels), requested=requested)
    obs = lifecycle.observe_run(AGENT_ID)
    assert (obs.requested.model, obs.served.model, obs.served.model_status) == (model, model, "observed")


@pytest.mark.parametrize(
    "scenario",
    [
        {"get": _raw(stderr="boom", exit_code=1), "list": _raw(json.dumps(_page([_item(**FULL_LABELS), None, _item(served_model="grok-3", served_effort="low")])))},
        {"get": _j(_item()), "list": _j(_page([_item(status="paused", **FULL_LABELS)]))},
        {"get": _j(_item(status="paused", **FULL_LABELS)), "list": _j(_page([_item()]))},
        {"get": _raw(stderr="boom", exit_code=1), "list": _j(_page([_item(**FULL_LABELS), _item(run_id="o1"), _item(run_id="o2")]))},
        {"get": _j(_item()), "list": _j(_page([_item(**FULL_LABELS)], "p2")), "list:p2": _raw("{not-json")},
    ],
    ids=["get-failed-list-malformed", "list-unrecognized", "get-unrecognized", "list-truncated", "list-page-2-malformed"],
)
def test_invalid_sources_carry_no_attribution(tmp_path: Path, scenario: dict[str, Any]) -> None:
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario, max_list_items=2)
    obs = lifecycle.observe_run(AGENT_ID)
    assert (obs.state, obs.reason) == ("active", "matched")
    assert (obs.served, obs.activity_evidence, obs.execution_evidence, obs.machine, obs.cli_version) == (
        ServedAttribution(), "unknown", "unknown", "unknown", "unknown"
    )
    assert lifecycle.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")


def test_valid_list_record_still_attributes_when_get_is_unlabelled(tmp_path: Path) -> None:
    scenario = {"get": _j(_item()), "list": _j(_page([_item(**FULL_LABELS)]))}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario)
    obs = lifecycle.observe_run(AGENT_ID)
    assert (obs.served, obs.machine, obs.cli_version) == (
        ServedAttribution("grok-4.7", "high", "observed", "observed"), "gce-runner-1", "1.4.0"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model_status": f"bad-{SENTINEL}"},
        {"model_status": None},
        {"model_status": 123},
        {"model_status": [SENTINEL]},
        {"effort_status": f"bad-{SENTINEL}"},
        {"effort_status": None},
        {"effort_status": [SENTINEL]},
        {"model": None, "model_status": "observed"},
        {"model": "grok-auto", "model_status": "observed"},
        {"model": "grok-unknown", "model_status": "observed"},
        {"model": f"mystery-{SENTINEL}", "model_status": "observed"},
        {"model": f"grok-{SENTINEL}-token", "model_status": "observed"},
        {"model": XAI_KEY, "model_status": "observed"},
        {"model": 42, "model_status": "observed"},
        {"model": "grok-4.7", "model_status": "unknown"},
        {"model": f"grok-{SENTINEL}", "model_status": "conflicting"},
        {"model": "", "model_status": "unknown"},
        {"effort": None, "effort_status": "observed"},
        {"effort": "HIGH", "effort_status": "observed"},
        {"effort": f"{SENTINEL}-secret", "effort_status": "observed"},
        {"effort": True, "effort_status": "observed"},
        {"effort": "high", "effort_status": "unknown"},
        {"effort": f"{SENTINEL}", "effort_status": "conflicting"},
        {"effort": "", "effort_status": "unknown"},
        {"model": None, "effort": "high", "model_status": "conflicting", "effort_status": "observed"},
    ],
)
def test_served_attribution_rejects_inconsistent_status(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError) as exc_info:
        ServedAttribution(**kwargs)
    assert SENTINEL not in str(exc_info.value)
    assert XAI_KEY not in str(exc_info.value)

    for valid in (
        ServedAttribution(),
        ServedAttribution("grok-4.7", "high", "observed", "observed"),
        ServedAttribution("grok-4.7", None, "observed", "unknown"),
        ServedAttribution("grok-4.7", None, "observed", "conflicting"),
        ServedAttribution(None, "low", "unknown", "observed"),
        ServedAttribution(None, None, "conflicting", "unknown"),
        ServedAttribution(None, None, "conflicting", "conflicting"),
        ServedAttribution(None, None, "unknown", "conflicting"),
    ):
        assert isinstance(valid, ServedAttribution)


@pytest.mark.parametrize(
    "bad_work_root",
    [
        "",
        "   ",
        Path("   "),
        f"bad-{SENTINEL}\nline",
        f"bad-{SENTINEL}\rline",
        f"bad-{SENTINEL}\x00nul",
        f"bad-{SENTINEL}\udfff",
        Path(f"bad-{SENTINEL}\nline"),
        123,
        True,
        b"/tmp/bytes",
        [f"/tmp/{SENTINEL}"],
    ],
)
def test_config_validates_work_root(tmp_path: Path, bad_work_root: Any) -> None:
    default_cfg = GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path)
    assert default_cfg.work_root is None

    none_cfg = GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, work_root=None)
    assert none_cfg.work_root is None

    missing_path = tmp_path / "uncreated-path-root"
    path_cfg = GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, work_root=missing_path)
    assert path_cfg.work_root == missing_path
    assert not missing_path.exists()

    missing_str = tmp_path / "uncreated-str-root"
    str_cfg = GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, work_root=str(missing_str))
    assert str_cfg.work_root == missing_str
    assert isinstance(str_cfg.work_root, Path)
    assert not missing_str.exists()

    with pytest.raises(ValueError) as exc_info:
        GrokCliLifecycleConfig(cli_binary="grok", home=tmp_path, work_root=bad_work_root)
    assert SENTINEL not in str(exc_info.value)


def test_publish_account_bounds_redaction(tmp_path: Path) -> None:
    assert MAX_STATE_BYTES == 16384
    assert STATE_SCHEMA_VERSION == 1

    assert _publish_account(ACCOUNT) == ACCOUNT
    redacted_email = _publish_account(f"{SENTINEL}@example.com")
    assert redacted_email == "[redacted-email]"
    assert SENTINEL not in redacted_email
    redacted_key = _publish_account(XAI_KEY)
    assert redacted_key == "[redacted-token]"
    assert XAI_KEY not in redacted_key

    multi_email = " ".join(["a@b.co"] * 18)
    assert len(multi_email) == 125
    bounded = _publish_account(multi_email)
    assert bounded == "[redacted-account]"
    assert _publish_account(bounded) == "[redacted-account]"
    assert len(bounded) <= 128

    bound_raw = BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account=multi_email)
    bound_redacted = BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account=bounded)
    assert bound_redacted.account == "[redacted-account]"

    scenario = {"get": _j(_item(account=multi_email)), "list": _j(_page([_item(account=multi_email)]))}
    lifecycle, _log, _home = _make_lifecycle(tmp_path, scenario, account=multi_email)
    obs = lifecycle.observe_run(AGENT_ID)
    assert obs.account == "[redacted-account]"
    assert len(obs.account) <= 128

    for blank in ("", "   ", "\x01\x02"):
        assert _publish_account(blank) == "[redacted-account]"

    digest = _sha256_hex(multi_email)
    assert _SHA256_HEX_PATTERN.fullmatch(digest) is not None
    assert digest == hashlib.sha256(multi_email.encode("utf-8")).hexdigest()

    persisted = PersistedRunState(bound=bound_raw)
    assert (persisted.observation, persisted.stop, persisted.machine, persisted.cli_version) == (
        None, None, "unknown", "unknown"
    )
    with pytest.raises(FrozenInstanceError):
        setattr(persisted, "machine", "other")

    loaded = _LoadedState(state=persisted, account_sha256=digest)
    assert loaded.state == persisted
    assert loaded.account_sha256 == digest
    with pytest.raises(FrozenInstanceError):
        setattr(loaded, "account_sha256", "0" * 64)


def _state_obs(
    state: str = "active",
    reason: str = "matched",
    remote_status: str = "running",
    *,
    account: str = ACCOUNT,
    run_id: str = RUN_ID,
    requested: RequestedProfile | None = None,
    served: ServedAttribution | None = None,
    activity_evidence: str = "unknown",
    execution_evidence: str = "unknown",
    machine: str = "unknown",
    cli_version: str = "unknown",
) -> RunObservation:
    return RunObservation(
        state, reason, account, run_id, remote_status,
        requested or RequestedProfile(), served or ServedAttribution(),
        activity_evidence, execution_evidence, machine, cli_version,
    )


def _loaded_state(
    *,
    agent_id: str = AGENT_ID,
    run_id: str = RUN_ID,
    raw_account: str = ACCOUNT,
    account: str | None = None,
    requested: RequestedProfile | None = None,
    observation: Any = None,
    stop: Any = None,
    machine: str = "unknown",
    cli_version: str = "unknown",
    account_sha256: str | None = None,
) -> _LoadedState:
    bound = BoundRun(
        agent_id=agent_id,
        run_id=run_id,
        account=_publish_account(raw_account) if account is None else account,
        requested=requested or RequestedProfile(),
    )
    return _LoadedState(
        state=PersistedRunState(bound, observation, stop, machine, cli_version),
        account_sha256=_sha256_hex(raw_account) if account_sha256 is None else account_sha256,
    )


def _assert_state_outage(exc_info: pytest.ExceptionInfo[RunnerOutage], expected_message: str) -> None:
    exc = exc_info.value
    assert str(exc) == expected_message
    assert exc.__cause__ is None
    assert exc.__context__ is None
    for text in (str(exc), repr(exc), repr(exc.__cause__), repr(exc.__context__)):
        assert SENTINEL not in text
        assert XAI_KEY not in text


def test_state_round_trips() -> None:
    req = RequestedProfile(model="grok-4.7", effort="high")
    served = ServedAttribution("grok-4.7", "high", "observed", "observed")
    active_obs = _state_obs(
        "active", "matched", "running", requested=req, served=served,
        activity_evidence="observed", execution_evidence="observed", machine="gce-runner-1", cli_version="1.4.0",
    )
    ended_obs = _state_obs(
        "ended", "matched", "completed", requested=req,
        served=ServedAttribution(None, None, "conflicting", "unknown"), machine="gce-runner-1", cli_version="1.4.0",
    )
    unknown_obs = _state_obs("unknown", "timeout", "unknown", requested=req)
    auth_obs = _state_obs("unknown", "auth-failed", "unknown", requested=req)
    conflict_obs = _state_obs("conflicting", "account-mismatch", "unknown", requested=req)
    token_obs = _state_obs("active", "matched", "queued", run_id="[redacted-token]")

    cases = [
        _loaded_state(),
        _loaded_state(agent_id="agent-é-🚀"),
        _loaded_state(requested=req, observation=active_obs, machine="gce-runner-1", cli_version="1.4.0"),
        _loaded_state(requested=req, observation=unknown_obs, machine="gce-runner-1", cli_version="1.4.0"),
        _loaded_state(run_id=XAI_KEY, observation=token_obs),
        _loaded_state(
            requested=req, observation=ended_obs,
            stop=StopOutcome("confirmed", True, True, "confirmed", ended_obs, True),
            machine="gce-runner-1", cli_version="1.4.0",
        ),
        _loaded_state(requested=req, stop=StopOutcome("confirmed", True, False, "confirmed", ended_obs, True)),
        _loaded_state(requested=req, stop=StopOutcome("already-ended", True, False, "already-ended", ended_obs, False)),
        _loaded_state(stop=StopOutcome("refused", False, False, "missing-remote-stop-command", None, False)),
        _loaded_state(
            stop=StopOutcome(
                "refused", False, False,
                "missing-remote-stop-command, attended-receipt-not-unattended-capability", None, False,
            ),
        ),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, False, "account-mismatch", conflict_obs, False)),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, False, "auth-failed", auth_obs, False)),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, True, "acknowledged-still-active", active_obs, True)),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, False, "local-exit-still-active", active_obs, True)),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, False, "stop-timeout-still-active", active_obs, True)),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, True, "timeout", unknown_obs, True)),
        _loaded_state(requested=req, stop=StopOutcome("unconfirmed", False, False, "account-mismatch", conflict_obs, True)),
    ]

    for loaded in cases:
        raw = _serialize_state(loaded)
        assert isinstance(raw, bytes) and raw.isascii() and len(raw) <= MAX_STATE_BYTES
        assert _deserialize_state(raw, loaded.state.bound.agent_id) == loaded

    pad_base = len(_serialize_state(_loaded_state(agent_id="a")))
    exact_max = _loaded_state(agent_id="a" * (MAX_STATE_BYTES - pad_base + 1))
    exact_raw = _serialize_state(exact_max)
    assert len(exact_raw) == MAX_STATE_BYTES
    assert _deserialize_state(exact_raw, exact_max.state.bound.agent_id) == exact_max


@pytest.mark.parametrize(
    ("raw_account", "expected_published"),
    [
        (f"{SENTINEL}@example.com", "[redacted-email]"),
        (XAI_KEY, "[redacted-token]"),
        (" ".join([f"{SENTINEL}@b.co"] * 10), "[redacted-account]"),
    ],
    ids=["email", "xai-token", "oversize-expanded"],
)
def test_persisted_account_never_leaks_sentinel(raw_account: str, expected_published: str) -> None:
    published = _publish_account(raw_account)
    assert published == expected_published
    obs = _state_obs("active", "matched", "running", account=published)
    loaded = _loaded_state(raw_account=raw_account, observation=obs)
    assert loaded.account_sha256 == _sha256_hex(raw_account)

    raw = _serialize_state(loaded)
    decoded = _deserialize_state(raw, AGENT_ID)
    assert decoded == loaded and decoded.state.bound.account == expected_published
    for surface in (raw.decode("ascii"), repr(decoded)):
        assert SENTINEL not in surface
        assert XAI_KEY not in surface


def _mutated_payload(base: dict[str, Any], mutator: Any) -> bytes:
    payload = json.loads(json.dumps(base))
    mutator(payload)
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _unmatched_obs_dict(base_dict: dict[str, Any], state: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {
        **base_dict["observation"],
        "state": state,
        "reason": reason,
        "remote_status": "unknown",
        "served": {"model": None, "effort": None, "model_status": "unknown", "effort_status": "unknown"},
        "activity_evidence": "unknown",
        "execution_evidence": "unknown",
        "machine": "unknown",
        "cli_version": "unknown",
        **extra,
    }


def test_deserialize_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    req = RequestedProfile(model="grok-4.7", effort="high")
    active_obs = _state_obs(
        "active", "matched", "running", requested=req,
        served=ServedAttribution("grok-4.7", "high", "observed", "observed"),
        activity_evidence="observed", execution_evidence="observed", machine="gce-runner-1", cli_version="1.4.0",
    )
    ended_obs = _state_obs("ended", "matched", "completed", requested=req)
    base_loaded = _loaded_state(
        requested=req, observation=active_obs,
        stop=StopOutcome("confirmed", True, True, "confirmed", ended_obs, True),
        machine="gce-runner-1", cli_version="1.4.0",
    )
    base_bytes = _serialize_state(base_loaded)
    base_dict = json.loads(base_bytes.decode("ascii"))

    malformed_cases: list[Any] = [
        "not-bytes", None, 123, bytearray(base_bytes),
        b"\xff\xfe" + SENTINEL.encode("utf-8"),
        f'{{"{SENTINEL}":'.encode("utf-8"),
        f'{{"{SENTINEL}":1,"{SENTINEL}":2}}'.encode("utf-8"),
        base_bytes[:-1] + f',"{SENTINEL}":1,"{SENTINEL}":2}}'.encode("utf-8"),
        b'{"schema_version":NaN}', b'{"schema_version":Infinity}',
        b'{"schema_version":-Infinity}', b'{"schema_version":1e1000}',
    ]
    for raw in malformed_cases:
        with pytest.raises(RunnerOutage) as exc_info:
            _deserialize_state(raw, AGENT_ID)
        _assert_state_outage(exc_info, "grok-cli state: malformed")

    with pytest.raises(RunnerOutage) as deep_exc:
        _deserialize_state(b"[" * 5000 + b"]" * 5000, AGENT_ID)
    assert str(deep_exc.value) in {"grok-cli state: malformed", "grok-cli state: invalid"}
    assert deep_exc.value.__cause__ is None and deep_exc.value.__context__ is None

    for oversize_raw in (
        b" " * (MAX_STATE_BYTES + 1),
        SENTINEL.encode("utf-8") * (MAX_STATE_BYTES // len(SENTINEL) + 2),
    ):
        with pytest.raises(RunnerOutage) as exc_info:
            _deserialize_state(oversize_raw, AGENT_ID)
        _assert_state_outage(exc_info, "grok-cli state: oversize")

    bad_agent_ids: list[Any] = ["other-agent", 123]
    for bad_agent_id in bad_agent_ids:
        with pytest.raises(RunnerOutage) as exc_info:
            _deserialize_state(base_bytes, bad_agent_id)
        _assert_state_outage(exc_info, "grok-cli state: invalid")

    invalid_raw_cases: list[bytes] = [
        b"null", b"[]", b"123", b'"hello"',
        _mutated_payload(base_dict, lambda p: p.pop("machine")),
        _mutated_payload(base_dict, lambda p: p.__setitem__(f"extra_{SENTINEL}", 1)),
        _mutated_payload(base_dict, lambda p: p["bound"].pop("run_id")),
        _mutated_payload(base_dict, lambda p: p["bound"].__setitem__("extra", 1)),
        _mutated_payload(base_dict, lambda p: p["bound"]["requested"].pop("effort")),
        _mutated_payload(base_dict, lambda p: p["bound"]["requested"].__setitem__("extra", 1)),
        _mutated_payload(base_dict, lambda p: p["observation"]["served"].pop("effort_status")),
        _mutated_payload(base_dict, lambda p: p["observation"]["served"].__setitem__("extra", 1)),
        _mutated_payload(base_dict, lambda p: p["observation"].pop("cli_version")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("extra", 1)),
        _mutated_payload(base_dict, lambda p: p["stop"].pop("stop_invoked")),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("extra", 1)),
        _mutated_payload(base_dict, lambda p: p["stop"]["observation"].pop("state")),
        _mutated_payload(base_dict, lambda p: p["stop"]["observation"].__setitem__("extra", 1)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("schema_version", 0)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("schema_version", 2)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("schema_version", True)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("schema_version", "1")),
        _mutated_payload(base_dict, lambda p: p.__setitem__("schema_version", 1.0)),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("confirmed", 1)),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("acknowledged", 0)),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("stop_invoked", 1)),
        _mutated_payload(base_dict, lambda p: p["bound"]["requested"].__setitem__("model", 123)),
        _mutated_payload(base_dict, lambda p: p["observation"]["served"].__setitem__("effort", True)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("machine", None)),
        _mutated_payload(base_dict, lambda p: p["bound"].__setitem__("agent_id", 42)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("account_sha256", 99)),
        base_bytes.replace(f'"{AGENT_ID}"'.encode("ascii"), rb'"agent-\udfff"'),
        _mutated_payload(base_dict, lambda p: p["bound"].__setitem__("account", f"{SENTINEL}@example.com")),
        _mutated_payload(base_dict, lambda p: p["bound"].__setitem__("account", XAI_KEY)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("account_sha256", "A" * 64)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("account_sha256", "a" * 63)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("account_sha256", "g" * 64)),
        _mutated_payload(base_dict, lambda p: p.__setitem__("account_sha256", "a" * 64 + "\n")),
        _mutated_payload(base_dict, lambda p: p.__setitem__("machine", f"{SENTINEL}-token")),
        _mutated_payload(base_dict, lambda p: p.__setitem__("cli_version", "")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("account", "other-acct")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("run_id", "other-run")),
        _mutated_payload(base_dict, lambda p: p["observation"]["requested"].__setitem__("effort", "low")),
        _mutated_payload(
            base_dict,
            lambda p: (
                p["bound"].__setitem__("run_id", XAI_KEY),
                p["observation"].__setitem__("run_id", XAI_KEY),
                p["stop"]["observation"].__setitem__("run_id", "[redacted-token]"),
            ),
        ),
        _mutated_payload(base_dict, lambda p: p["observation"]["served"].update({"model": None, "model_status": "observed"})),
        _mutated_payload(
            base_dict,
            lambda p: p["observation"]["served"].update(
                {"model": None, "effort": "high", "model_status": "conflicting", "effort_status": "observed"}
            ),
        ),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("state", "paused")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("reason", "timeout")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("remote_status", "completed")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("activity_evidence", "yes")),
        _mutated_payload(base_dict, lambda p: p["observation"].__setitem__("machine", f"{SENTINEL}-secret")),
        _mutated_payload(base_dict, lambda p: p["stop"]["observation"].__setitem__("remote_status", "running")),
        _mutated_payload(base_dict, lambda p: p.__setitem__("observation", _unmatched_obs_dict(base_dict, "unknown", "unbound-run"))),
        _mutated_payload(base_dict, lambda p: p.__setitem__("observation", _unmatched_obs_dict(base_dict, "unknown", "account-mismatch"))),
        _mutated_payload(
            base_dict,
            lambda p: p.__setitem__("observation", _unmatched_obs_dict(base_dict, "conflicting", "account-mismatch", machine="gce-runner-1")),
        ),
        _mutated_payload(base_dict, lambda p: p.__setitem__("observation", _unmatched_obs_dict(base_dict, "conflicting", "timeout"))),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("status", "failed")),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("confirmed", False)),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("stop_invoked", False)),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("reason", "already-ended")),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("observation", None)),
        _mutated_payload(base_dict, lambda p: p["stop"].__setitem__("observation", base_dict["observation"])),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update({"status": "already-ended", "confirmed": True, "acknowledged": True, "stop_invoked": False, "reason": "already-ended"}),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update({"status": "already-ended", "confirmed": True, "acknowledged": False, "stop_invoked": True, "reason": "already-ended"}),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update({"status": "refused", "confirmed": False, "acknowledged": False, "stop_invoked": False, "reason": "", "observation": None}),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "refused", "confirmed": False, "acknowledged": False, "stop_invoked": False, "reason": "missing-cloud-get, missing-cloud-get", "observation": None}
            ),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "refused", "confirmed": False, "acknowledged": False, "stop_invoked": False, "reason": "missing-cloud-get", "observation": base_dict["stop"]["observation"]}
            ),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update({"status": "refused", "confirmed": False, "acknowledged": True, "stop_invoked": False, "reason": "missing-cloud-get", "observation": None}),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update({"status": "unconfirmed", "confirmed": False, "acknowledged": False, "stop_invoked": False, "reason": "matched", "observation": base_dict["observation"]}),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "unconfirmed", "confirmed": False, "acknowledged": True, "stop_invoked": True, "reason": "local-exit-still-active", "observation": base_dict["observation"]}
            ),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "unconfirmed", "confirmed": False, "acknowledged": False, "stop_invoked": True, "reason": "acknowledged-still-active", "observation": base_dict["observation"]}
            ),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "unconfirmed", "confirmed": False, "acknowledged": False, "stop_invoked": False, "reason": "timeout", "observation": _unmatched_obs_dict(base_dict, "unknown", "timeout")}
            ),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "unconfirmed", "confirmed": False, "acknowledged": True, "stop_invoked": True, "reason": "cli-failed", "observation": _unmatched_obs_dict(base_dict, "unknown", "timeout")}
            ),
        ),
        _mutated_payload(
            base_dict,
            lambda p: p["stop"].update(
                {"status": "unconfirmed", "confirmed": False, "acknowledged": False, "stop_invoked": True, "reason": "confirmed", "observation": base_dict["stop"]["observation"]}
            ),
        ),
    ]
    for raw in invalid_raw_cases:
        with pytest.raises(RunnerOutage) as exc_info:
            _deserialize_state(raw, AGENT_ID)
        _assert_state_outage(exc_info, "grok-cli state: invalid")

    def _raise_recursion(_raw: str) -> object:
        raise RecursionError(SENTINEL)

    monkeypatch.setattr("lib.qa_runners.grok_cli_lifecycle._loads_strict_json", _raise_recursion)
    with pytest.raises(RunnerOutage) as rec_exc:
        _deserialize_state(base_bytes, AGENT_ID)
    _assert_state_outage(rec_exc, "grok-cli state: malformed")


def test_serialize_refuses_invalid_or_oversize() -> None:
    class _StrSub(str):
        pass

    bad_state_obj: Any = {}
    bad_bound_obj: Any = {}
    invalid_loaded_cases: list[Any] = [
        None,
        {},
        PersistedRunState(bound=BoundRun(agent_id=AGENT_ID, run_id=RUN_ID, account=ACCOUNT)),
        _LoadedState(state=bad_state_obj, account_sha256=_sha256_hex(ACCOUNT)),
        _LoadedState(state=PersistedRunState(bound=bad_bound_obj), account_sha256=_sha256_hex(ACCOUNT)),
        _loaded_state(agent_id=_StrSub(AGENT_ID)),
        _loaded_state(account=f"{SENTINEL}@example.com"),
        _loaded_state(account=XAI_KEY),
        _loaded_state(account_sha256="not-a-sha256"),
        _loaded_state(machine=f"{SENTINEL}-token"),
        _loaded_state(observation=_state_obs("unknown", "unbound-run", "unknown")),
        _loaded_state(observation={}),
        _loaded_state(stop=StopOutcome("refused", True, False, "missing-cloud-get", None, False)),
        _loaded_state(stop={}),
    ]
    for bad in invalid_loaded_cases:
        with pytest.raises(RunnerOutage) as exc_info:
            _serialize_state(bad)
        _assert_state_outage(exc_info, "grok-cli state: invalid")

    oversize_loaded = _loaded_state(agent_id=f"{SENTINEL}-" + "a" * MAX_STATE_BYTES)
    with pytest.raises(RunnerOutage) as exc_info:
        _serialize_state(oversize_loaded)
    _assert_state_outage(exc_info, "grok-cli state: oversize")


def test_state_file_names_hash_agent_id() -> None:
    agent_id = f"../{SENTINEL}/α"
    stem = hashlib.sha256(agent_id.encode()).hexdigest()
    assert lifecycle._state_file_names(agent_id) == (stem, f"{stem}.json", f"{stem}.lock")
    with pytest.raises(ValueError):
        lifecycle._state_file_names(" ")


def test_open_runs_dir_read_only_does_not_create(tmp_path: Path) -> None:
    root = tmp_path / "missing"
    with lifecycle._open_runs_dir(root, create=False) as fd:
        assert fd is None
    assert not root.exists()
    root.mkdir()
    with lifecycle._open_runs_dir(root, create=False) as fd:
        assert fd is None
    assert not (root / "runs").exists()


def test_write_state_bytes_atomic_0600_no_tmp(tmp_path: Path) -> None:
    root = tmp_path / "parent" / "work"
    runs = root / "runs"
    stem, name, lock = lifecycle._state_file_names(AGENT_ID)
    old = os.umask(0)
    try:
        with lifecycle._open_runs_dir(root, create=True) as fd, lifecycle._locked_run_file(fd, lock):
            for raw in (b"original", b"new"):
                lifecycle._write_state_bytes(fd, stem, name, raw)
                assert lifecycle._read_state_bytes(fd, name) == raw
                assert {p.name: stat.S_IMODE(p.stat().st_mode) for p in runs.iterdir()} == {name: 0o600, lock: 0o600}
    finally:
        os.umask(old)


@pytest.mark.parametrize("failure", ["fchmod", "write", "fsync", "replace"])
def test_write_state_bytes_failure_cleans_tmp_and_preserves_prior(tmp_path: Path, monkeypatch, failure: str) -> None:
    stem, name, lock = lifecycle._state_file_names(AGENT_ID)
    runs = tmp_path / "runs"

    def fail(*args, **kwargs):
        raise OSError(errno.EIO, SENTINEL, str(tmp_path))

    with lifecycle._open_runs_dir(tmp_path, create=True) as fd, lifecycle._locked_run_file(fd, lock):
        (runs / name).write_bytes(b"prior")
        monkeypatch.setattr(os, failure, fail)
        with pytest.raises(RunnerOutage) as exc:
            lifecycle._write_state_bytes(fd, stem, name, b"next")
        _assert_state_outage(exc, "grok-cli state: io-error")
        assert str(tmp_path) not in repr(exc.value)
        assert (runs / name).read_bytes() == b"prior"
        assert not list(runs.glob("*.tmp"))


def test_write_state_bytes_directory_sync_failure_after_replace(tmp_path: Path, monkeypatch) -> None:
    stem, name, _ = lifecycle._state_file_names(AGENT_ID)
    runs = tmp_path / "runs"
    fsync = os.fsync

    def sync_file_only(fd: int) -> None:
        if fd == runs_fd:
            raise OSError(errno.EIO, SENTINEL, str(tmp_path))
        fsync(fd)

    with lifecycle._open_runs_dir(tmp_path, create=True) as runs_fd:
        monkeypatch.setattr(os, "fsync", sync_file_only)
        with pytest.raises(RunnerOutage) as exc:
            lifecycle._write_state_bytes(runs_fd, stem, name, b"new")
        _assert_state_outage(exc, "grok-cli state: io-error")
        assert (runs / name).read_bytes() == b"new"
        assert not list(runs.glob("*.tmp"))


def test_write_state_bytes_leaves_colliding_temp_untouched(tmp_path: Path, monkeypatch) -> None:
    stem, name, _ = lifecycle._state_file_names(AGENT_ID)
    with lifecycle._open_runs_dir(tmp_path, create=True) as fd:
        monkeypatch.setattr(lifecycle.secrets, "token_hex", lambda size: "a" * (2 * size))
        collision = tmp_path / "runs" / f".{stem}.{'a' * 16}.tmp"
        collision.write_bytes(b"other")
        with pytest.raises(RunnerOutage) as exc:
            lifecycle._write_state_bytes(fd, stem, name, b"new")
        _assert_state_outage(exc, "grok-cli state: io-error")
        assert collision.read_bytes() == b"other"


def test_read_state_bytes_bounded(tmp_path: Path) -> None:
    _, name, _ = lifecycle._state_file_names(AGENT_ID)
    with lifecycle._open_runs_dir(tmp_path, create=True) as fd:
        assert lifecycle._read_state_bytes(fd, name) is None
        (tmp_path / "runs" / name).write_bytes(b"x" * (3 * MAX_STATE_BYTES))
        raw = lifecycle._read_state_bytes(fd, name)
        assert raw == b"x" * (MAX_STATE_BYTES + 1)
        with pytest.raises(RunnerOutage, match="oversize"):
            _deserialize_state(raw, AGENT_ID)


@pytest.mark.parametrize("create", [False, True], ids=["read", "write"])
@pytest.mark.parametrize("location", ["root", "runs", "state", "lock"])
@pytest.mark.parametrize("kind", ["symlink", "dangling", "fifo", "wrong-type"])
def test_state_store_refuses_unsafe_entries(tmp_path: Path, create: bool, location: str, kind: str) -> None:
    stem, name, lock = lifecycle._state_file_names(AGENT_ID)
    root = tmp_path / SENTINEL
    runs = root / "runs"
    path = {"root": root, "runs": runs, "state": runs / name, "lock": runs / lock}[location]
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = location in ("root", "runs")
    if kind in ("symlink", "dangling"):
        target = tmp_path / "target"
        if kind == "symlink":
            if directory:
                target.mkdir()
            else:
                target.write_bytes(b"untouched")
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    elif directory:
        path.touch()
    else:
        path.mkdir()

    runner, log_path, _ = _make_lifecycle(tmp_path, {}, bind=False, work_root=root)
    with pytest.raises(LaunchFailed) as error:
        if create:
            runner.register_run(BoundRun(AGENT_ID, RUN_ID, ACCOUNT))
        else:
            runner.load_state(AGENT_ID)
    assert AGENT_ID not in runner._bindings
    failures = [error.value]
    for operation in (runner.observe_run, runner.describe, runner.stop_run, runner.stop):
        with pytest.raises(LaunchFailed) as failure_info:
            operation(AGENT_ID)
        failures.append(failure_info.value)
    assert _read_log(log_path) == []
    if kind == "symlink" and not directory:
        assert target.read_bytes() == b"untouched"

    with pytest.raises(LaunchFailed) as exc:
        with lifecycle._open_runs_dir(root, create=create) as fd:
            assert fd is not None
            with lifecycle._locked_run_file(fd, lock):
                if create:
                    lifecycle._write_state_bytes(fd, stem, name, b"new")
                else:
                    lifecycle._read_state_bytes(fd, name)
    for failure in (*failures, exc.value):
        assert str(failure) == "grok-cli state: unsafe path"
        assert failure.__cause__ is failure.__context__ is None
        assert SENTINEL not in repr(failure) and str(tmp_path) not in repr(failure)


def test_state_store_pins_runs_directory(tmp_path: Path) -> None:
    stem, name, lock = lifecycle._state_file_names(AGENT_ID)
    runs, original = tmp_path / "runs", tmp_path / "original"
    with lifecycle._open_runs_dir(tmp_path, create=True) as fd:
        runs.rename(original)
        runs.mkdir()
        with lifecycle._open_runs_dir(tmp_path, create=False) as other:
            assert lifecycle._thread_lock_for(fd, lock) is not lifecycle._thread_lock_for(other, lock)
        with lifecycle._locked_run_file(fd, lock):
            lifecycle._write_state_bytes(fd, stem, name, b"pinned")
            assert lifecycle._read_state_bytes(fd, name) == b"pinned"
    assert (original / name).read_bytes() == b"pinned"
    assert (original / lock).is_file()
    assert not list(runs.iterdir())


def test_state_store_scrubs_directory_close_error(tmp_path: Path, monkeypatch) -> None:
    close = os.close

    def fail(fd: int) -> None:
        close(fd)
        if fd == runs_fd:
            raise OSError(errno.EIO, SENTINEL, str(tmp_path))

    monkeypatch.setattr(os, "close", fail)
    with pytest.raises(RunnerOutage) as exc:
        with lifecycle._open_runs_dir(tmp_path, create=True) as runs_fd:
            assert runs_fd is not None
    _assert_state_outage(exc, "grok-cli state: io-error")


def test_write_state_bytes_rechecks_target_before_replace(tmp_path: Path, monkeypatch) -> None:
    stem, name, _ = lifecycle._state_file_names(AGENT_ID)
    runs = tmp_path / "runs"

    def swap_target(fd: int) -> None:
        (runs / name).symlink_to(tmp_path / SENTINEL)

    with lifecycle._open_runs_dir(tmp_path, create=True) as fd:
        monkeypatch.setattr(os, "fsync", swap_target)
        with pytest.raises(LaunchFailed, match="unsafe path"):
            lifecycle._write_state_bytes(fd, stem, name, b"new")
        assert (runs / name).is_symlink()
        assert not list(runs.glob("*.tmp"))


def test_locked_run_file_flock_and_thread_serialization(tmp_path: Path) -> None:
    _, _, lock = lifecycle._state_file_names(AGENT_ID)
    started = threading.Event()
    events = []

    def contend(fd: int) -> None:
        started.set()
        with lifecycle._locked_run_file(fd, lock):
            events.append("second")

    with (
        lifecycle._open_runs_dir(tmp_path, create=True) as first,
        lifecycle._open_runs_dir(tmp_path, create=False) as second,
    ):
        thread_lock = lifecycle._thread_lock_for(first, lock)
        assert thread_lock is lifecycle._thread_lock_for(second, lock)
        assert thread_lock is not lifecycle._thread_lock_for(first, "other.lock")
        with ThreadPoolExecutor(max_workers=1) as pool:
            with lifecycle._locked_run_file(first, lock):
                assert thread_lock.locked()
                with (tmp_path / "runs" / lock).open("rb") as other:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                future = pool.submit(contend, second)
                assert started.wait(5)
                events.append("first leaving")
            future.result(timeout=5)
        assert events == ["first leaving", "second"]
        with (tmp_path / "runs" / lock).open("rb") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize(
    ("account", "published"),
    [
        (ACCOUNT, ACCOUNT),
        (f"{SENTINEL}@example.com", "[redacted-email]"),
        (XAI_KEY, "[redacted-token]"),
        (f"{SENTINEL}@b.co " + " ".join(["a@b.co"] * 15), "[redacted-account]"),
    ],
    ids=["plain", "email", "xai-token", "oversize-expanded"],
)
def test_register_run_persists_redacted_state(tmp_path: Path, account: str, published: str) -> None:
    root = tmp_path / "work"
    requested = RequestedProfile("grok-4.7", "high")
    scenario = _labelled("running", {"account": account}, {"account": account})
    writer, log, _ = _make_lifecycle(tmp_path, scenario, bind=False, work_root=root)
    old = os.umask(0)
    try:
        writer.register_run(BoundRun(AGENT_ID, RUN_ID, account, requested))
    finally:
        os.umask(old)
    assert not writer._bindings
    assert not writer._described
    assert not writer._binding_versions
    _, name, lock = lifecycle._state_file_names(AGENT_ID)
    runs = root / "runs"
    assert {p.name: stat.S_IMODE(p.stat().st_mode) for p in runs.iterdir()} == {name: 0o600, lock: 0o600}
    for path in runs.iterdir():
        raw = path.read_bytes()
        assert SENTINEL.encode() not in raw and XAI_KEY.encode() not in raw

    reader, _, _ = _make_lifecycle(tmp_path, scenario, bind=False, work_root=root)
    expected = PersistedRunState(BoundRun(AGENT_ID, RUN_ID, published, requested))
    assert reader.load_state(AGENT_ID) == expected
    assert reader._load_state_entry(AGENT_ID) == _LoadedState(expected, _sha256_hex(account))
    assert not log.exists()
    assert writer.observe_run(AGENT_ID).reason == "matched"


def test_lifecycle_without_work_root(tmp_path: Path) -> None:
    runner, _, _ = _make_lifecycle(tmp_path, _obs("running"))
    assert runner.observe_run(AGENT_ID).reason == "matched"
    assert runner.load_state(AGENT_ID) is None
    assert runner._update_state_entry(AGENT_ID, lambda _: pytest.fail("unexpected update")) is None
    with pytest.raises(RunnerOutage, match="grok-cli state: invalid"):
        runner._write_state_entry(_loaded_state(account=XAI_KEY))
    with pytest.raises(ValueError, match="bound must be a BoundRun"):
        runner.register_run(None)
    with pytest.raises(ValueError, match="agent_id"):
        runner.load_state(" ")
    with pytest.raises(ValueError, match="agent_id"):
        runner._update_state_entry("", lambda _: None)
    assert not (tmp_path / "runs").exists()


def test_load_state_miss_creates_nothing(tmp_path: Path) -> None:
    root = tmp_path / "work"
    runner, _, _ = _make_lifecycle(tmp_path, {}, bind=False, work_root=root)
    for path in (root, root / "runs"):
        assert runner.load_state(AGENT_ID) is None
        assert not path.exists()
        path.mkdir()
    assert runner.load_state(AGENT_ID) is None
    assert not list((root / "runs").iterdir())


def test_register_run_preserves_state_on_failure_and_resets_on_success(tmp_path: Path, monkeypatch) -> None:
    runner, _, _ = _make_lifecycle(tmp_path, _labelled("running", {"machine": "host"}, {}), work_root=tmp_path)
    assert runner.observe_run(AGENT_ID).reason == "matched"
    ended = _state_obs("ended", "matched", "completed")
    stop = StopOutcome("confirmed", True, True, "confirmed", ended, True)
    prior = _loaded_state(observation=ended, stop=stop, machine="host", cli_version="2.0.1")
    runner._write_state_entry(prior)
    new = BoundRun(AGENT_ID, "run-2", "another")

    def fail_replace(*args, **kwargs):
        raise OSError(errno.EIO, SENTINEL, str(tmp_path))

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(RunnerOutage) as exc:
            runner.register_run(new)
    _assert_state_outage(exc, "grok-cli state: io-error")
    assert not list((tmp_path / "runs").glob("*.tmp"))
    assert runner.load_state(AGENT_ID) == prior.state
    assert runner.describe(AGENT_ID).machine == "host"
    assert runner.observe_run(AGENT_ID).reason == "matched"

    runner.register_run(new)
    assert runner.describe(AGENT_ID).machine == "unknown"
    assert runner._load_state_entry(AGENT_ID) == _LoadedState(PersistedRunState(new), _sha256_hex(new.account))


def test_register_run_oversize_leaves_no_binding_or_files(tmp_path: Path) -> None:
    root = tmp_path / "work"
    runner, _, _ = _make_lifecycle(tmp_path, {}, bind=False, work_root=root)
    agent_id = SENTINEL + "a" * MAX_STATE_BYTES
    with pytest.raises(RunnerOutage) as exc:
        runner.register_run(BoundRun(agent_id, RUN_ID, ACCOUNT))
    _assert_state_outage(exc, "grok-cli state: oversize")
    assert not root.exists()
    assert runner.observe_run(agent_id).reason == "unbound-run"


def test_update_state_entry_serializes_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, _, _ = _make_lifecycle(tmp_path, {}, work_root=tmp_path)
    second, _, _ = _make_lifecycle(tmp_path, {}, bind=False, work_root=tmp_path)
    _, _, lock = lifecycle._state_file_names(AGENT_ID)
    entered, contending = threading.Event(), threading.Event()
    updated = _loaded_state(machine="host")
    thread_lock_for = lifecycle._thread_lock_for

    def track_lock(fd, name):
        thread_lock = thread_lock_for(fd, name)
        if name == lock:
            assert thread_lock.locked()
            contending.set()
        return thread_lock

    def hold(current):
        assert current == _loaded_state()
        with (tmp_path / "runs" / lock).open("rb") as fd:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        entered.set()
        assert contending.wait(5)
        return updated

    with ThreadPoolExecutor(max_workers=2) as pool, monkeypatch.context() as patch:
        writer = pool.submit(first._update_state_entry, AGENT_ID, hold)
        assert entered.wait(5)
        patch.setattr(lifecycle, "_thread_lock_for", track_lock)
        other = pool.submit(second._update_state_entry, "other", lambda _: _loaded_state(agent_id="other"))
        assert other.result(timeout=5) == _loaded_state(agent_id="other")
        reader = pool.submit(second._update_state_entry, AGENT_ID, lambda _: None)
        assert writer.result(timeout=5) == reader.result(timeout=5) == updated
    assert second.load_state(AGENT_ID) == updated.state


def test_update_state_entry_rejects_invalid_replacements(tmp_path: Path) -> None:
    runner, _, _ = _make_lifecycle(tmp_path, {}, work_root=tmp_path)
    _, name, _ = lifecycle._state_file_names(AGENT_ID)
    path = tmp_path / "runs" / name
    before = path.stat()
    assert runner._update_state_entry(AGENT_ID, lambda _: None) == _loaded_state()
    for invalid in (_loaded_state(agent_id="other"), _loaded_state(account=XAI_KEY), {}):
        with pytest.raises(RunnerOutage) as exc:
            runner._update_state_entry(AGENT_ID, lambda _, entry=invalid: entry)
        _assert_state_outage(exc, "grok-cli state: invalid")
    assert path.stat().st_ino == before.st_ino
    assert runner._load_state_entry(AGENT_ID) == _loaded_state()


def test_load_and_update_state_fail_closed_on_disk(tmp_path: Path) -> None:
    runner, _, _ = _make_lifecycle(tmp_path, {}, work_root=tmp_path)
    _, name, _ = lifecycle._state_file_names(AGENT_ID)
    path = tmp_path / "runs" / name
    ended = _state_obs("ended", "matched", "completed")
    stop = StopOutcome("confirmed", True, True, "confirmed", ended, True)
    base = json.loads(path.read_bytes())
    completed = json.loads(_serialize_state(_loaded_state(observation=ended, stop=stop)))
    cases = [
        (b"\xff" + SENTINEL.encode(), "malformed"),
        (b"{", "malformed"),
        (b'{"schema_version":1,"schema_version":1}', "malformed"),
        (b" " * (MAX_STATE_BYTES + 1), "oversize"),
        (_mutated_payload(base, lambda p: p["bound"].update(agent_id="other")), "invalid"),
        (_mutated_payload(base, lambda p: p["bound"].update(account=f"{SENTINEL}@example.com")), "invalid"),
        (_mutated_payload(base, lambda p: p["bound"].update(account=XAI_KEY)), "invalid"),
        (_mutated_payload(completed, lambda p: p["observation"].update(state="active")), "invalid"),
        (_mutated_payload(completed, lambda p: p["stop"].update(confirmed=False)), "invalid"),
    ]
    for raw, reason in cases:
        path.write_bytes(raw)
        with pytest.raises(RunnerOutage) as exc:
            runner.load_state(AGENT_ID)
        _assert_state_outage(exc, f"grok-cli state: {reason}")
        with pytest.raises(RunnerOutage) as exc:
            runner._update_state_entry(AGENT_ID, lambda _: pytest.fail("corrupt state reached updater"))
        _assert_state_outage(exc, f"grok-cli state: {reason}")
        assert path.read_bytes() == raw


@pytest.mark.parametrize(
    ("get_extra", "list_extra", "expected_served"),
    [row[1:] for row in ATTRIBUTION_CASES],
    ids=[row[0] for row in ATTRIBUTION_CASES],
)
def test_observe_run_reconstructs_attribution_and_evidence_on_fresh_instance(
    tmp_path: Path,
    get_extra: dict[str, Any],
    list_extra: dict[str, Any],
    expected_served: ServedAttribution,
) -> None:
    root = tmp_path / "work"
    bound = BoundRun(AGENT_ID, RUN_ID, ACCOUNT, REQUESTED)
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    registrar, _, _ = _make_lifecycle(reg_dir, {}, bind=False, work_root=root)
    registrar.register_run(bound)

    active_dir = tmp_path / "active"
    active_dir.mkdir()
    active_runner, _, _ = _make_lifecycle(
        active_dir, _labelled("running", get_extra, list_extra), bind=False, work_root=root
    )
    active_obs = active_runner.observe_run(AGENT_ID)
    assert (active_obs.state, active_obs.reason, active_obs.remote_status) == ("active", "matched", "running")
    assert active_obs.requested == REQUESTED
    assert active_obs.served == expected_served
    assert (active_obs.activity_evidence, active_obs.execution_evidence) == ("unknown", "unknown")

    reader_dir = tmp_path / "reader"
    reader_dir.mkdir()
    reader, reader_log, _ = _make_lifecycle(reader_dir, {}, bind=False, work_root=root)
    assert reader.load_state(AGENT_ID) == PersistedRunState(bound, observation=active_obs)
    assert _read_log(reader_log) == []

    ended_get = {
        **get_extra,
        "activity_evidence": "observed",
        "execution_evidence": "observed",
        "machine": "gce-runner-1",
        "cli_version": "2.0.1",
    }
    ended_list = {**list_extra, "activity_evidence": "observed", "execution_evidence": "observed"}
    ended_dir = tmp_path / "ended"
    ended_dir.mkdir()
    ended_runner, _, _ = _make_lifecycle(
        ended_dir, _labelled("completed", ended_get, ended_list), bind=False, work_root=root
    )
    assert ended_runner.status(AGENT_ID) == "ended"

    reloaded = reader.load_state(AGENT_ID)
    assert reloaded is not None and reloaded.observation is not None
    assert reloaded.bound == bound
    assert (reloaded.observation.state, reloaded.observation.reason, reloaded.observation.remote_status) == (
        "ended",
        "matched",
        "completed",
    )
    assert reloaded.observation.requested == REQUESTED
    assert reloaded.observation.served == expected_served
    assert (reloaded.observation.activity_evidence, reloaded.observation.execution_evidence) == (
        "observed",
        "observed",
    )
    assert (reloaded.machine, reloaded.cli_version) == ("gce-runner-1", "2.0.1")
    assert _read_log(reader_log) == []


@pytest.mark.parametrize(
    ("account", "published", "spoofs"),
    [
        (ACCOUNT, ACCOUNT, ["wrong-acct", "\udfff"]),
        (f"{SENTINEL}@example.com", "[redacted-email]", ["[redacted-email]", "other@example.com", "\udfff"]),
        (XAI_KEY, "[redacted-token]", ["[redacted-token]", "xai-" + "B" * 24, "\udfff"]),
        (
            f"{SENTINEL}@b.co " + " ".join(["a@b.co"] * 15),
            "[redacted-account]",
            ["[redacted-account]", "other@b.co", "\udfff"],
        ),
    ],
    ids=["plain", "email", "xai-token", "oversize-expanded"],
)
def test_observe_run_account_sha256_and_spoof_rejection(
    tmp_path: Path, account: str, published: str, spoofs: list[str]
) -> None:
    root = tmp_path / "work"
    unbound_dir = tmp_path / "unbound"
    unbound_dir.mkdir()
    unbound, unbound_log, _ = _make_lifecycle(unbound_dir, {}, bind=False, work_root=root)
    for directory in (root, root / "runs"):
        assert unbound.observe_run(AGENT_ID) == RunObservation("unknown", "unbound-run", "", "", "unknown")
        assert unbound.status(AGENT_ID) == "running"
        assert unbound.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")
        assert not directory.exists()
        assert _read_log(unbound_log) == []
        directory.mkdir()
    assert unbound.observe_run(AGENT_ID).reason == "unbound-run"
    assert unbound.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")
    assert not list((root / "runs").iterdir())
    assert _read_log(unbound_log) == []

    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    registrar, _, _ = _make_lifecycle(reg_dir, {}, bind=False, work_root=root)
    registrar.register_run(BoundRun(AGENT_ID, RUN_ID, account))

    match_dir = tmp_path / "match"
    match_dir.mkdir()
    matcher, _, _ = _make_lifecycle(
        match_dir, _labelled("running", {"account": account}, {"account": account}), bind=False, work_root=root
    )
    matched = matcher.observe_run(AGENT_ID)
    assert (matched.state, matched.reason, matched.account) == ("active", "matched", published)
    assert SENTINEL not in repr(matched) and XAI_KEY not in repr(matched)
    loaded = unbound.load_state(AGENT_ID)
    assert loaded is not None and loaded.observation == matched

    for index, spoof in enumerate(spoofs):
        for source, scenario in (
            ("get", _labelled("completed", {"account": spoof}, {"account": account})),
            ("list", _labelled("completed", {"account": account}, {"account": spoof})),
        ):
            spoof_dir = tmp_path / f"spoof-{index}-{source}"
            spoof_dir.mkdir()
            observer, _, _ = _make_lifecycle(spoof_dir, scenario, bind=False, work_root=root)
            obs = observer.observe_run(AGENT_ID)
            assert (obs.state, obs.reason, obs.account) == ("conflicting", "account-mismatch", published)
            assert observer.status(AGENT_ID) == "running"
            reloaded = unbound.load_state(AGENT_ID)
            assert reloaded is not None and reloaded.observation == obs


def test_describe_offline_from_persisted_state_without_spawning(tmp_path: Path) -> None:
    root = tmp_path / "work"
    labelled = {
        "get": _j(_item(machine="gce-runner-1", cli_version="2.0.1")),
        "list": _j(_page([_item(machine="gce-runner-1")])),
    }
    failed = {"get": _raw(stderr="boom", exit_code=1), "list": _raw(stderr="boom", exit_code=1)}
    unlabelled = _obs("running")
    scenario = {key: [labelled[key], failed[key], unlabelled[key]] for key in ("get", "list")}

    writer_dir = tmp_path / "writer"
    writer_dir.mkdir()
    writer, writer_log, _ = _make_lifecycle(writer_dir, scenario, bind=False, cli_version="1.9.0", work_root=root)

    def offline_describe(agent_id: str) -> AgentInfo:
        probe_dir = tmp_path / f"probe-{agent_id}-{len(_read_log(writer_log))}-{len(list(tmp_path.iterdir()))}"
        probe_dir.mkdir()
        probe, probe_log, _ = _make_lifecycle(probe_dir, {}, bind=False, cli_version="1.9.0", work_root=root)
        info = probe.describe(agent_id)
        assert _read_log(probe_log) == []
        return info

    assert offline_describe("never-bound") == AgentInfo("unknown", "grok-cli-1.9.0")
    assert not root.exists()

    writer.register_run(BoundRun(AGENT_ID, RUN_ID, ACCOUNT))
    assert offline_describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-1.9.0")
    assert _read_log(writer_log) == []

    first = writer.observe_run(AGENT_ID)
    assert (first.machine, first.cli_version) == ("gce-runner-1", "2.0.1")
    assert offline_describe(AGENT_ID) == AgentInfo("gce-runner-1", "grok-cli-2.0.1")

    ended = _state_obs("ended", "matched", "completed")
    stop = StopOutcome("confirmed", True, True, "confirmed", ended, True)
    writer._write_state_entry(
        _loaded_state(observation=first, stop=stop, machine="gce-runner-1", cli_version="2.0.1")
    )

    second = writer.observe_run(AGENT_ID)
    assert (second.state, second.reason) == ("unknown", "cli-failed")
    assert offline_describe(AGENT_ID) == AgentInfo("gce-runner-1", "grok-cli-2.0.1")
    after_fail = writer.load_state(AGENT_ID)
    assert after_fail is not None and after_fail.observation == second and after_fail.stop == stop

    writer.register_run(BoundRun(AGENT_ID, RUN_ID, ACCOUNT))
    assert offline_describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-1.9.0")

    third = writer.observe_run(AGENT_ID)
    assert (third.state, third.reason) == ("active", "matched")
    assert offline_describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-1.9.0")


def test_observe_run_concurrent_rebind_does_not_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    first_email = f"{SENTINEL}-first@example.com"
    second_email = f"{SENTINEL}-second@example.com"
    real_run_cli = lifecycle._run_cli

    def observe_with_midflight_hook(
        name: str, initial: BoundRun, scenario: dict[str, Any], hook: Any
    ) -> tuple[RunObservation, GrokCliLifecycle]:
        case_dir = tmp_path / name
        case_dir.mkdir()
        runner, _, _ = _make_lifecycle(case_dir, scenario, bind=False, work_root=root)
        runner.register_run(initial)
        fired = False

        def intercept(config: GrokCliLifecycleConfig, args: Any) -> Any:
            nonlocal fired
            if not fired:
                fired = True
                hook()
            return real_run_cli(config, args)

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "_run_cli", intercept)
            obs = runner.observe_run(AGENT_ID)
        assert fired
        return obs, runner

    rebound = BoundRun(AGENT_ID, "run-2", "other-acct", RequestedProfile("grok-4.7", "high"))
    rebind_dir = tmp_path / "rebinder"
    rebind_dir.mkdir()
    rebinder, _, _ = _make_lifecycle(rebind_dir, {}, bind=False, work_root=root)

    obs1, reader = observe_with_midflight_hook(
        "rebind-run-id",
        BoundRun(AGENT_ID, RUN_ID, ACCOUNT, RequestedProfile("grok-4.7", "low")),
        _labelled("running", {"machine": "stale-host", "cli_version": "1.0.0"}, {}),
        lambda: rebinder.register_run(rebound),
    )
    assert obs1.reason == "matched"
    assert reader.load_state(AGENT_ID) == PersistedRunState(rebound)
    assert reader.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")

    same_placeholder_rebound = BoundRun(AGENT_ID, RUN_ID, second_email, REQUESTED)
    obs2, reader2 = observe_with_midflight_hook(
        "rebind-email-sha",
        BoundRun(AGENT_ID, RUN_ID, first_email, REQUESTED),
        _labelled("running", {"account": first_email, "machine": "stale-host"}, {"account": first_email}),
        lambda: rebinder.register_run(same_placeholder_rebound),
    )
    assert obs2.reason == "matched"
    loaded_entry = reader2._load_state_entry(AGENT_ID)
    assert loaded_entry == _LoadedState(
        PersistedRunState(BoundRun(AGENT_ID, RUN_ID, "[redacted-email]", REQUESTED)),
        _sha256_hex(second_email),
    )
    assert reader2.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")

    _, state_name, _ = lifecycle._state_file_names(AGENT_ID)
    state_path = root / "runs" / state_name
    obs3, reader3 = observe_with_midflight_hook(
        "delete-midflight",
        BoundRun(AGENT_ID, RUN_ID, ACCOUNT),
        _labelled("running", {"machine": "stale-host"}, {}),
        state_path.unlink,
    )
    assert obs3.reason == "matched"
    assert not state_path.exists()
    assert reader3.load_state(AGENT_ID) is None
    assert reader3.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")


def test_observe_run_and_describe_fail_closed_on_corrupt_state(tmp_path: Path) -> None:
    root = tmp_path / "work"
    runner, log_path, _ = _make_lifecycle(tmp_path, _obs("running"), work_root=root)
    _, name, _ = lifecycle._state_file_names(AGENT_ID)
    path = root / "runs" / name
    base = json.loads(path.read_bytes())
    cases = [
        (b"{", "malformed"),
        (b'{"schema_version":1,"schema_version":1}', "malformed"),
        (b" " * (MAX_STATE_BYTES + 1), "oversize"),
        (_mutated_payload(base, lambda p: p["bound"].update(agent_id="other")), "invalid"),
        (_mutated_payload(base, lambda p: p["bound"].update(account=XAI_KEY)), "invalid"),
    ]
    for raw, reason in cases:
        path.write_bytes(raw)
        for operation in (runner.observe_run, runner.describe, runner.stop_run, runner.stop):
            with pytest.raises(RunnerOutage) as exc:
                operation(AGENT_ID)
            _assert_state_outage(exc, f"grok-cli state: {reason}")
        assert _read_log(log_path) == []
        assert path.read_bytes() == raw


def test_observe_run_persisted_files_zero_sentinel_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_stdout_marker = "RAW_STDOUT_MARKER_7382"
    raw_stderr_marker = "RAW_STDERR_MARKER_7382"
    monkeypatch.setenv("XAI_API_KEY", XAI_KEY)
    monkeypatch.setenv("GROK_API_KEY", SENTINEL)
    monkeypatch.setenv("UNRELATED_AMBIENT_VAR", SENTINEL)

    for acct_idx, account in enumerate((f"{SENTINEL}@example.com", XAI_KEY)):
        root = tmp_path / f"work-{acct_idx}"
        reg_dir = tmp_path / f"reg-{acct_idx}"
        reg_dir.mkdir()
        registrar, _, _ = _make_lifecycle(reg_dir, {}, bind=False, work_root=root)
        registrar.register_run(BoundRun(AGENT_ID, RUN_ID, account, REQUESTED))

        for h_idx, hostile in enumerate(HOSTILE_VALUES):
            extra = {
                **{key: hostile for key in LABEL_KEYS},
                "account": account,
                "model": f"grok-{SENTINEL}",
                "requested_model": f"grok-{SENTINEL}",
                f"{SENTINEL}_extra": XAI_KEY,
            }
            case_dir = tmp_path / f"hostile-{acct_idx}-{h_idx}"
            case_dir.mkdir()
            observer, _, _ = _make_lifecycle(
                case_dir,
                {"get": _j(_item(**extra)), "list": _j(_page([_item(**extra)]))},
                bind=False,
                work_root=root,
            )
            obs = observer.observe_run(AGENT_ID)
            assert obs.reason == "matched"
            for surface in (repr(obs), repr(observer.describe(AGENT_ID)), repr(observer.load_state(AGENT_ID))):
                for forbidden in (SENTINEL, XAI_KEY, raw_stdout_marker, raw_stderr_marker):
                    assert forbidden not in surface

        fail_dir = tmp_path / f"fail-{acct_idx}"
        fail_dir.mkdir()
        fail_observer, _, _ = _make_lifecycle(
            fail_dir,
            {
                "get": _raw(
                    f"{raw_stdout_marker} {SENTINEL} {XAI_KEY}",
                    stderr=f"HTTP 401 Unauthorized {raw_stderr_marker} {SENTINEL} {XAI_KEY}",
                    exit_code=1,
                ),
                "list": _raw(
                    f"{raw_stdout_marker} {SENTINEL} {XAI_KEY}",
                    stderr=f"login required {raw_stderr_marker} {SENTINEL} {XAI_KEY}",
                    exit_code=1,
                ),
            },
            bind=False,
            work_root=root,
        )
        failed = fail_observer.observe_run(AGENT_ID)
        assert (failed.state, failed.reason) == ("unknown", "auth-failed")

        persisted_files = list((root / "runs").iterdir())
        assert persisted_files
        for path in persisted_files:
            content = path.read_bytes()
            for forbidden in (SENTINEL, XAI_KEY, raw_stdout_marker, raw_stderr_marker):
                assert forbidden.encode("utf-8") not in content


def test_observe_run_releases_locks_across_every_cli_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    registrar, _, _ = _make_lifecycle(reg_dir, {}, bind=False, work_root=root)
    registrar.register_run(BoundRun(AGENT_ID, RUN_ID, ACCOUNT, REQUESTED))

    _, _, lock_name = lifecycle._state_file_names(AGENT_ID)
    lock_path = root / "runs" / lock_name
    with lifecycle._open_runs_dir(root, create=False) as runs_fd:
        assert runs_fd is not None
        thread_lock = lifecycle._thread_lock_for(runs_fd, lock_name)

    scenario = {
        "get": _j(_item(status="completed", machine="gce-runner-1", cli_version="2.0.1")),
        "list": _j(_page([_item(run_id="other-1", status="running")], "p2")),
        "list:p2": _j(_page([_item(status="completed", machine="gce-runner-1", cli_version="2.0.1")])),
    }
    obs_dir = tmp_path / "obs"
    obs_dir.mkdir()
    observer, log_path, _ = _make_lifecycle(
        obs_dir,
        scenario,
        bind=False,
        extra_env={"GROK_TEST_LOCK_FILE": str(lock_path)},
        work_root=root,
    )

    real_run_cli = lifecycle._run_cli
    thread_lock_states: list[bool] = []

    def check_unlocked(config: GrokCliLifecycleConfig, args: Any) -> Any:
        thread_lock_states.append(thread_lock.locked())
        return real_run_cli(config, args)

    monkeypatch.setattr(lifecycle, "_run_cli", check_unlocked)
    obs = observer.observe_run(AGENT_ID)
    assert (obs.state, obs.reason) == ("ended", "matched")
    assert thread_lock_states == [False, False, False]

    entries = _read_log(log_path)
    assert [entry["argv"] for entry in entries] == [
        ["cloud", "get", RUN_ID, "--format", "json"],
        ["cloud", "list", "--format", "json"],
        ["cloud", "list", "--format", "json", "--cursor", "p2"],
    ]
    assert all(entry.get("lock_acquired") is True for entry in entries)

    assert not thread_lock.locked()
    with lock_path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle, fcntl.LOCK_UN)
    reloaded = registrar.load_state(AGENT_ID)
    assert reloaded is not None and reloaded.observation == obs
    assert registrar.describe(AGENT_ID) == AgentInfo("gce-runner-1", "grok-cli-2.0.1")


def test_observe_run_intervening_observation_does_not_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    bound = BoundRun(AGENT_ID, RUN_ID, ACCOUNT, REQUESTED)
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    first, _, _ = _make_lifecycle(first_dir, _obs("running"), bind=False, work_root=root)
    first.register_run(bound)

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second, _, _ = _make_lifecycle(
        second_dir,
        _labelled(
            "completed",
            {"execution_evidence": "observed", "machine": "box1", "cli_version": "2.0.1"},
            {"execution_evidence": "observed", "machine": "box1", "cli_version": "2.0.1"},
        ),
        bind=False,
        work_root=root,
    )

    reader_dir = tmp_path / "reader"
    reader_dir.mkdir()
    reader, _, _ = _make_lifecycle(reader_dir, {}, bind=False, work_root=root)

    entered, release = threading.Event(), threading.Event()
    real_persist = first._persist_bound

    def paused_persist(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(5)
        return real_persist(*args, **kwargs)

    monkeypatch.setattr(first, "_persist_bound", paused_persist)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(first.observe_run, AGENT_ID)
        assert entered.wait(5)
        newer = second.observe_run(AGENT_ID)
        assert (newer.state, newer.execution_evidence, newer.machine) == ("ended", "observed", "box1")
        mid_state = reader.load_state(AGENT_ID)
        assert mid_state is not None and mid_state.observation == newer
        assert reader.describe(AGENT_ID) == AgentInfo("box1", "grok-cli-2.0.1")
        release.set()
        stale = pending.result(timeout=5)
    assert (stale.state, stale.execution_evidence, stale.machine) == ("active", "unknown", "unknown")

    final_state = reader.load_state(AGENT_ID)
    assert final_state is not None and final_state.observation is not None
    assert (final_state.observation.state, final_state.observation.execution_evidence) == ("ended", "observed")
    assert final_state.machine == "box1"
    assert reader.describe(AGENT_ID) == AgentInfo("box1", "grok-cli-2.0.1")

    rereg_root = tmp_path / "rereg-work"
    rereg_first_dir = tmp_path / "rereg-first"
    rereg_first_dir.mkdir()
    rereg_first, _, _ = _make_lifecycle(
        rereg_first_dir,
        _labelled("running", {"machine": "stale-host"}, {"machine": "stale-host"}),
        bind=False,
        work_root=rereg_root,
    )
    rereg_first.register_run(bound)
    rereg_second_dir = tmp_path / "rereg-second"
    rereg_second_dir.mkdir()
    rereg_second, _, _ = _make_lifecycle(rereg_second_dir, {}, bind=False, work_root=rereg_root)

    real_rereg_persist = rereg_first._persist_bound

    def rereg_midflight(*args: Any, **kwargs: Any) -> Any:
        rereg_second.register_run(bound)
        return real_rereg_persist(*args, **kwargs)

    monkeypatch.setattr(rereg_first, "_persist_bound", rereg_midflight)
    assert rereg_first.observe_run(AGENT_ID).reason == "matched"
    assert rereg_second.load_state(AGENT_ID) == PersistedRunState(bound)
    assert rereg_second.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")

    ro_root = tmp_path / "ro-work"
    ro_writer_dir = tmp_path / "ro-writer"
    ro_writer_dir.mkdir()
    ro_writer, _, _ = _make_lifecycle(
        ro_writer_dir,
        _labelled(
            "completed",
            {"execution_evidence": "observed", "machine": "box2"},
            {"execution_evidence": "observed", "machine": "box2"},
        ),
        bind=False,
        work_root=ro_root,
    )
    ro_writer.register_run(bound)
    ro_reader_dir = tmp_path / "ro-reader"
    ro_reader_dir.mkdir()
    ro_reader, _, _ = _make_lifecycle(ro_reader_dir, {}, bind=False, work_root=ro_root)

    real_ro_persist = ro_writer._persist_bound

    def read_midflight(*args: Any, **kwargs: Any) -> Any:
        assert ro_reader.load_state(AGENT_ID) == PersistedRunState(bound)
        assert ro_reader.describe(AGENT_ID) == AgentInfo("unknown", "grok-cli-unknown")
        return real_ro_persist(*args, **kwargs)

    monkeypatch.setattr(ro_writer, "_persist_bound", read_midflight)
    persisted_obs = ro_writer.observe_run(AGENT_ID)
    assert (persisted_obs.state, persisted_obs.execution_evidence) == ("ended", "observed")
    ro_state = ro_reader.load_state(AGENT_ID)
    assert ro_state is not None and ro_state.observation == persisted_obs
    assert ro_reader.describe(AGENT_ID).machine == "box2"


def test_stop_run_stays_on_one_binding_across_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_a, run_b = "run-A", "run-B"
    bound_a = BoundRun(AGENT_ID, run_a, ACCOUNT)
    bound_b = BoundRun(AGENT_ID, run_b, ACCOUNT)

    root1 = tmp_path / "work-rebind-before"
    scenario1 = {
        "help": _raw(STOP_HELP),
        f"get:{run_a}": _j(_item(run_id=run_a, status="running")),
        f"get:{run_b}": [_j(_item(run_id=run_b, status="running")), _j(_item(run_id=run_b, status="completed"))],
        "list": [
            _j(_page([_item(run_id=run_a, status="running"), _item(run_id=run_b, status="running")])),
            _j(_page([_item(run_id=run_a, status="running"), _item(run_id=run_b, status="completed")])),
        ],
        f"stop:{run_a}": _j({"id": run_a, "account": ACCOUNT, "acknowledged": True}),
        f"stop:{run_b}": _j({"id": run_b, "account": ACCOUNT, "acknowledged": True}),
    }
    first_dir = tmp_path / "first1"
    first_dir.mkdir()
    first, first_log, _ = _make_lifecycle(first_dir, scenario1, bind=False, work_root=root1)
    first.register_run(bound_a)

    second_dir = tmp_path / "second1"
    second_dir.mkdir()
    second, _, _ = _make_lifecycle(second_dir, {}, bind=False, work_root=root1)
    second.register_run(bound_b)

    outcome1 = first.stop_run(AGENT_ID)
    assert (outcome1.status, outcome1.confirmed, outcome1.acknowledged, outcome1.stop_invoked) == (
        "confirmed",
        True,
        True,
        True,
    )
    assert outcome1.observation is not None and outcome1.observation.run_id == run_b
    assert _argvs(first_log) == [
        ["cloud", "--help"],
        ["cloud", "get", run_b, "--format", "json"],
        ["cloud", "list", "--format", "json"],
        ["cloud", "stop", run_b, "--format", "json"],
        ["cloud", "get", run_b, "--format", "json"],
        ["cloud", "list", "--format", "json"],
    ]

    root2 = tmp_path / "work-rebind-midflight"
    scenario2 = {
        "help": _raw(STOP_HELP),
        f"get:{run_a}": _j(_item(run_id=run_a, status="running")),
        f"get:{run_b}": _j(_item(run_id=run_b, status="completed")),
        "list": _j(_page([_item(run_id=run_a, status="running"), _item(run_id=run_b, status="completed")])),
        f"stop:{run_a}": _j({"id": run_a, "account": ACCOUNT, "acknowledged": True}),
        f"stop:{run_b}": _j({"id": run_b, "account": ACCOUNT, "acknowledged": True}),
    }
    mid_first_dir = tmp_path / "mid-first"
    mid_first_dir.mkdir()
    mid_first, mid_log, _ = _make_lifecycle(mid_first_dir, scenario2, bind=False, work_root=root2)
    mid_first.register_run(bound_a)

    mid_second_dir = tmp_path / "mid-second"
    mid_second_dir.mkdir()
    mid_second, _, _ = _make_lifecycle(mid_second_dir, {}, bind=False, work_root=root2)

    real_run_cli = lifecycle._run_cli
    rebound_once = False

    def rebind_on_first_get(config: GrokCliLifecycleConfig, args: Any) -> Any:
        nonlocal rebound_once
        if not rebound_once and tuple(args[:2]) == ("cloud", "get"):
            rebound_once = True
            mid_second.register_run(bound_b)
        return real_run_cli(config, args)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_run_cli", rebind_on_first_get)
        outcome2 = mid_first.stop_run(AGENT_ID)
    assert rebound_once
    assert (outcome2.status, outcome2.confirmed, outcome2.acknowledged, outcome2.reason, outcome2.stop_invoked) == (
        "unconfirmed",
        False,
        True,
        "acknowledged-still-active",
        True,
    )
    assert outcome2.observation is not None and outcome2.observation.run_id == run_a
    assert _argvs(mid_log) == [
        ["cloud", "--help"],
        ["cloud", "get", run_a, "--format", "json"],
        ["cloud", "list", "--format", "json"],
        ["cloud", "stop", run_a, "--format", "json"],
        ["cloud", "get", run_a, "--format", "json"],
        ["cloud", "list", "--format", "json"],
    ]
    assert mid_second.load_state(AGENT_ID) == PersistedRunState(bound_b)


@pytest.mark.parametrize(
    ("account", "spoof"),
    [
        (f"{SENTINEL}@example.com", "[redacted-email]"),
        (XAI_KEY, "[redacted-token]"),
        (f"{SENTINEL}@b.co " + " ".join(["a@b.co"] * 15), "[redacted-account]"),
        (ACCOUNT, "\udfff"),
    ],
    ids=["email", "token", "expanded", "surrogate"],
)
def test_stop_run_empty_cache_uses_persisted_state_and_verifies_ack_digest(
    tmp_path: Path, account: str, spoof: str
) -> None:
    root = tmp_path / "work"
    run_id = "run-A"
    identity = {"run_id": run_id, "account": account}
    active = _labelled("running", identity, identity)
    ended = _labelled("completed", identity, identity)
    fake_ack = _j({"id": run_id, "account": spoof, "acknowledged": True})
    real_ack = _j({"id": run_id, "account": account, "acknowledged": True})
    registrar, _, _ = _make_lifecycle(tmp_path, _stop_scenario([active], fake_ack), bind=False, work_root=root)
    registrar.register_run(BoundRun(AGENT_ID, run_id, account))
    config = registrar._config
    spoofed = GrokCliLifecycle(config).stop_run(AGENT_ID)
    assert (spoofed.status, spoofed.confirmed, spoofed.acknowledged, spoofed.reason) == (
        "unconfirmed", False, False, "stop-mismatched-ack-still-active",
    )
    reloaded = GrokCliLifecycle(config).load_state(AGENT_ID)
    assert reloaded is not None and reloaded.stop == spoofed
    with pytest.raises(RunnerOutage, match="stop-unconfirmed: stop-mismatched-ack-still-active"):
        GrokCliLifecycle(config).stop(AGENT_ID)

    fresh_dir = tmp_path / "fresh-stop"
    fresh_dir.mkdir()
    fresh, log, _ = _make_lifecycle(
        fresh_dir, _stop_scenario([active, active, ended] * 2, real_ack), bind=False, confirm_polls=2, work_root=root
    )
    confirmed = fresh.stop_run(AGENT_ID)
    assert (confirmed.status, confirmed.confirmed, confirmed.acknowledged, confirmed.stop_invoked) == (
        "confirmed", True, True, True,
    )
    assert SENTINEL not in repr(confirmed) and XAI_KEY not in repr(confirmed)
    observe = [["cloud", "get", run_id, "--format", "json"], ["cloud", "list", "--format", "json"]]
    assert _argvs(log) == [
        ["cloud", "--help"], *observe, ["cloud", "stop", run_id, "--format", "json"], *observe, *observe,
    ]
    reloaded = GrokCliLifecycle(config).load_state(AGENT_ID)
    assert reloaded is not None and reloaded.observation is not None and reloaded.observation.state == "ended"
    assert reloaded.stop == confirmed
    assert GrokCliLifecycle(fresh._config).stop(AGENT_ID) is None
    assert _stop_calls(log) == 2


@pytest.mark.parametrize(
    ("help_text", "status", "reason"),
    [
        (STOP_HELP, "unconfirmed", "unbound-run"),
        (GET_LIST_ONLY_HELP, "refused", "missing-remote-stop-command"),
    ],
)
def test_stop_run_unbound_creates_nothing(tmp_path: Path, help_text: str, status: str, reason: str) -> None:
    root = tmp_path / "work"
    runner, log, _ = _make_lifecycle(tmp_path, {"help": _raw(help_text)}, bind=False, work_root=root)
    for directory in (root, root / "runs"):
        outcome = runner.stop_run(AGENT_ID)
        assert (outcome.status, outcome.reason) == (status, reason)
        assert not outcome.confirmed and not outcome.stop_invoked
        assert not directory.exists()
        directory.mkdir()
    assert runner.stop_run(AGENT_ID) == outcome
    assert not list((root / "runs").iterdir())
    assert _argvs(log) == [["cloud", "--help"]] * 3


def _assert_reconstructed_stop(
    registrar: GrokCliLifecycle, log: Path, observation: RunObservation, outcome: StopOutcome
) -> None:
    calls = _argvs(log)
    reader = GrokCliLifecycle(registrar._config)
    bound = BoundRun(AGENT_ID, RUN_ID, ACCOUNT, REQUESTED)
    assert reader.load_state(AGENT_ID) == PersistedRunState(
        bound, observation, outcome, observation.machine, observation.cli_version
    )
    assert reader.describe(AGENT_ID) == AgentInfo(observation.machine, f"grok-cli-{observation.cli_version}")
    assert _argvs(log) == calls


@pytest.mark.parametrize(
    ("reply", "reason", "acknowledged"),
    [(ACK, "acknowledged-still-active", True), (_raw(), "local-exit-still-active", False)],
)
def test_stop_run_reconstructs_unconfirmed_attribution(
    tmp_path: Path, reply: dict[str, Any], reason: str, acknowledged: bool
) -> None:
    labels = {"served_model": "grok-3", "served_effort": "medium", "machine": "worker-1", "cli_version": "2.0"}
    active = _labelled("running", labels, {})
    registrar, log, _ = _make_lifecycle(
        tmp_path, _stop_scenario([ACTIVE, active], reply), requested=REQUESTED, work_root=tmp_path / "work"
    )
    outcome = GrokCliLifecycle(registrar._config).stop_run(AGENT_ID)
    expected = _state_obs(
        requested=REQUESTED, served=ServedAttribution("grok-3", "medium", "observed", "observed"),
        machine="worker-1", cli_version="2.0",
    )
    assert outcome == StopOutcome("unconfirmed", False, acknowledged, reason, expected, True)
    _assert_reconstructed_stop(registrar, log, expected, outcome)


@pytest.mark.parametrize("verb", ["stop", "cancel"])
def test_stop_run_reconstructs_confirmed_then_already_ended(tmp_path: Path, verb: str) -> None:
    labels = {"served_model": "grok-3", "execution_evidence": "observed", "machine": "worker-2", "cli_version": "3.0"}
    ended = _labelled("completed", {}, labels)
    registrar, log, _ = _make_lifecycle(
        tmp_path, _stop_scenario([ACTIVE, ended], verb=verb), requested=REQUESTED, work_root=tmp_path / "work"
    )
    expected = _state_obs(
        "ended", "matched", "completed", requested=REQUESTED,
        served=ServedAttribution("grok-3", None, "observed", "unknown"),
        execution_evidence="observed", machine="worker-2", cli_version="3.0",
    )
    confirmed = GrokCliLifecycle(registrar._config).stop_run(AGENT_ID)
    assert confirmed == StopOutcome("confirmed", True, True, "confirmed", expected, True)
    _assert_reconstructed_stop(registrar, log, expected, confirmed)

    already = GrokCliLifecycle(registrar._config).stop_run(AGENT_ID)
    assert already == StopOutcome("already-ended", True, False, "already-ended", expected, False)
    assert _stop_calls(log) == 1
    _assert_reconstructed_stop(registrar, log, expected, already)


def test_stop_run_reconstructs_precheck_conflict(tmp_path: Path) -> None:
    conflict = {"get": ACTIVE["get"], "list": ENDED["list"]}
    registrar, log, _ = _make_lifecycle(
        tmp_path, _stop_scenario([conflict]), requested=REQUESTED, work_root=tmp_path / "work"
    )
    outcome = GrokCliLifecycle(registrar._config).stop_run(AGENT_ID)
    expected = _state_obs("conflicting", "get-list-disagree", "unknown", requested=REQUESTED)
    assert outcome == StopOutcome("unconfirmed", False, False, "get-list-disagree", expected, False)
    assert _stop_calls(log) == 0
    _assert_reconstructed_stop(registrar, log, expected, outcome)


def test_stop_run_reconstructs_refusal_preserving_prior_observation(tmp_path: Path) -> None:
    scenario = _labelled("running", {"machine": "worker-1", "cli_version": "2.0"}, {})
    scenario["help"] = _raw(GET_LIST_ONLY_HELP)
    registrar, log, _ = _make_lifecycle(tmp_path, scenario, requested=REQUESTED, work_root=tmp_path / "work")
    prior = registrar.observe_run(AGENT_ID)
    assert (prior.machine, prior.cli_version) == ("worker-1", "2.0")
    receipt = AttendedStopReceipt(RUN_ID, ACCOUNT, True)
    outcome = GrokCliLifecycle(registrar._config).stop_run(AGENT_ID, attended_receipt=receipt)
    reason = "missing-remote-stop-command, attended-receipt-not-unattended-capability"
    assert outcome == StopOutcome("refused", False, False, reason, None, False)
    assert _argvs(log) == [*_observe_argvs(), ["cloud", "--help"]]
    _assert_reconstructed_stop(registrar, log, prior, outcome)
    with pytest.raises(LaunchFailed, match=f"unattended-stop-refused: {reason}"):
        GrokCliLifecycle(registrar._config).stop(AGENT_ID, attended_receipt=receipt)


@pytest.mark.parametrize("change", ["rebind-help", "rebind-stop", "delete-stop"])
def test_stop_run_concurrent_rebind_and_delete_do_not_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root = tmp_path / "work"
    account = "first@example.com"
    active = _labelled("running", {"account": account}, {"account": account})
    ack = _j({"id": RUN_ID, "account": account, "acknowledged": True})
    scenario = _stop_scenario([active], ack)
    if change == "rebind-help":
        scenario["help"] = _raw(GET_LIST_ONLY_HELP)
    writer, _, _ = _make_lifecycle(tmp_path, scenario, account=account, work_root=root)
    state_path = root / "runs" / lifecycle._state_file_names(AGENT_ID)[1]
    real_run_cli = lifecycle._run_cli
    replacement = BoundRun(AGENT_ID, "other-run" if change == "rebind-help" else RUN_ID, "second@example.com")

    def change_during_cli(config: GrokCliLifecycleConfig, args: Any) -> Any:
        if change == "rebind-help" and args[1] == "--help":
            writer.register_run(replacement)
        elif change == "rebind-stop" and args[1] == "stop":
            writer.register_run(replacement)
        elif change == "delete-stop" and args[1] == "stop":
            state_path.unlink()
        return real_run_cli(config, args)

    monkeypatch.setattr(lifecycle, "_run_cli", change_during_cli)
    outcome = GrokCliLifecycle(writer._config).stop_run(AGENT_ID)
    if change == "rebind-help":
        assert outcome.status == "refused"
    else:
        assert outcome.reason == "acknowledged-still-active"
    if change == "delete-stop":
        assert not state_path.exists()
    else:
        assert writer._load_state_entry(AGENT_ID) == _loaded_state(
            run_id=replacement.run_id, raw_account=replacement.account
        )


def test_stop_run_identical_registration_before_refusal_write_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer, _, _ = _make_lifecycle(tmp_path, {"help": _raw(GET_LIST_ONLY_HELP)}, work_root=tmp_path / "work")
    stopper = GrokCliLifecycle(writer._config)
    bound = BoundRun(AGENT_ID, RUN_ID, ACCOUNT)
    persist = stopper._persist_stop

    def register_again(target: lifecycle._BoundTarget, outcome: StopOutcome) -> None:
        writer.register_run(bound)
        persist(target, outcome)

    monkeypatch.setattr(stopper, "_persist_stop", register_again)
    assert stopper.stop_run(AGENT_ID).status == "refused"
    assert writer.load_state(AGENT_ID) == PersistedRunState(bound)


@pytest.mark.parametrize("capable", [True, False], ids=["paginated", "refused"])
def test_stop_run_releases_locks_across_every_cli_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capable: bool
) -> None:
    root = tmp_path / "work"
    _, _, lock_name = lifecycle._state_file_names(AGENT_ID)
    lock_path = root / "runs" / lock_name
    precheck = {"get": ACTIVE["get"], "list": _j(_page([], "p2"))}
    scenario = _stop_scenario([precheck, ACTIVE, ENDED])
    scenario["list:p2"] = ACTIVE["list"]
    if not capable:
        scenario["help"] = _raw(GET_LIST_ONLY_HELP)
    writer, log, _ = _make_lifecycle(
        tmp_path, scenario, work_root=root, confirm_polls=2, extra_env={"GROK_TEST_LOCK_FILE": str(lock_path)}
    )
    with lifecycle._open_runs_dir(root, create=False) as runs_fd:
        assert runs_fd is not None
        thread_lock = lifecycle._thread_lock_for(runs_fd, lock_name)
    real_run_cli = lifecycle._run_cli

    def check_unlocked(config: GrokCliLifecycleConfig, args: Any) -> Any:
        assert not thread_lock.locked()
        return real_run_cli(config, args)

    monkeypatch.setattr(lifecycle, "_run_cli", check_unlocked)
    outcome = GrokCliLifecycle(writer._config).stop_run(AGENT_ID)
    assert outcome.status == ("confirmed" if capable else "refused")
    expected = [["cloud", "--help"]]
    if capable:
        expected += [
            *_observe_argvs(),
            ["cloud", "list", "--format", "json", "--cursor", "p2"],
            ["cloud", "stop", RUN_ID, "--format", "json"],
            *_observe_argvs(),
            *_observe_argvs(),
        ]
    assert _argvs(log) == expected
    assert all(entry["lock_acquired"] for entry in _read_log(log))
    assert not thread_lock.locked()
    with lock_path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    state = writer.load_state(AGENT_ID)
    assert state is not None and state.stop == outcome


@pytest.mark.parametrize("hostile", HOSTILE_VALUES, ids=[f"hostile-{i}" for i in range(len(HOSTILE_VALUES))])
def test_stop_run_persisted_files_zero_sentinel_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hostile: Any
) -> None:
    root = tmp_path / "work"
    ambient = {"XAI_API_KEY": XAI_KEY, "GROK_API_KEY": SENTINEL, "UNRELATED_AMBIENT_VAR": SENTINEL}
    for key, value in ambient.items():
        monkeypatch.setenv(key, value)
    account = f"{SENTINEL}@example.com"
    labels = {key: hostile for key in LABEL_KEYS}
    labels["account"] = account
    labels["requested_model"] = XAI_KEY
    active = _labelled("running", labels, labels)
    stdout = f"RAW_STDOUT_MARKER {SENTINEL} {XAI_KEY}"
    stderr = f"RAW_STDERR_MARKER {SENTINEL} {XAI_KEY}"
    ack = _j({"id": RUN_ID, "account": account, "acknowledged": True, "extra": stdout}, stderr=stderr)
    failed = _raw(stdout, stderr=stderr, exit_code=1)
    scenario = _stop_scenario([active], [ack, failed])
    scenario["help"] = [_raw(STOP_HELP), _raw(STOP_HELP), failed]
    writer, log, _ = _make_lifecycle(tmp_path, scenario, account=account, requested=REQUESTED, work_root=root)
    runner = GrokCliLifecycle(writer._config)
    forbidden = (SENTINEL, XAI_KEY, "RAW_STDOUT_MARKER", "RAW_STDERR_MARKER")
    write = lifecycle._write_state_bytes

    def check_files(*args: Any) -> None:
        write(*args)
        for path in (root / "runs").iterdir():
            content = path.read_bytes()
            for marker in forbidden:
                assert marker.encode() not in content

    monkeypatch.setattr(lifecycle, "_write_state_bytes", check_files)
    outcome = runner.stop_run(AGENT_ID)
    assert outcome.reason == "acknowledged-still-active"
    assert outcome.observation == _state_obs(account="[redacted-email]", requested=REQUESTED)
    reader = GrokCliLifecycle(writer._config)
    state = reader.load_state(AGENT_ID)
    assert state is not None and state.stop == outcome
    with pytest.raises(RunnerOutage, match="stop-cli-failed-still-active") as failed_stop:
        runner.stop(AGENT_ID)
    with pytest.raises(LaunchFailed, match="probe-cli-failed") as refused:
        runner.stop(AGENT_ID)
    surfaces = (outcome, failed_stop.value, refused.value, reader.load_state(AGENT_ID), reader.describe(AGENT_ID))
    for marker in forbidden:
        assert marker not in repr(surfaces)
    assert all(ambient.keys().isdisjoint(entry["env_keys"]) for entry in _read_log(log))
