"""#785: unit and integration tests for the Claude Code cloud QA runner."""

from __future__ import annotations

import builtins
import contextlib
import errno
import hashlib
import http.server
import itertools
import json
import math
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import pytest

from lib import account_doctor, cli, lane_limit, live_settings, qa_evidence, qa_runners, qa_smoke, usage_readings
from lib.brief import render_qa_brief
from lib.brief.qa import WORKTREE, LaneFacts, pack_ids
from lib.commands import qa as qa_command
from lib.device_pool import UNREAD_RATE
from lib.factory_md import QA_RUNNERS, QaRunner, parse_factory_md
from lib.handoff import parse_comment
from lib.machines_yml import Account, Device, MachinesConfig, load_machines_yml, orch_host
from lib.orch_yml import OrchConfig, load_orch_yml
from lib.qa_cloud import (
    db_account_reader, latest_machines, read_account_states, recipient_serving, serving_accounts_for,
)
from lib.qa_lane_progress import CONFIRMED_STOP_REPLY_CLASSES, LAUNCH_FAILURE_PHASE, STOP_REPLY_CLASSES, StopReply
from lib.qa_runners import (
    AccountPool,
    AccountState,
    AccountStateReader,
    AccountTarget,
    EnvironmentMap,
    Lane,
    Launched,
    LaunchFailed,
    RunnerOutage,
    UsageLimit,
)
from lib.qa_runners import _claude_cloud_exec, claude_cloud, submission_uncertain
from lib.qa_runners._claude_cloud_exec import _looks_like_trust_prompt, repository_binding_tag
from lib.qa_runners.claude_cloud import (
    BINARY_ENV,
    CONFIG_DIR_ENV,
    ENVIRONMENTS_ENV,
    LAUNCH_TIMEOUT_ENV,
    REPO_CACHE_ENV,
    REPO_URL_TEMPLATE_ENV,
    RUNNER_NAME,
    STOP_TIMEOUT_ENV,
    WORK_ROOT_ENV,
    BotSshTarget,
    ClaudeCloudConfig,
    ClaudeCloudRunner,
    RunCommand,
    RunPtyCommand,
    _default_run,
    _default_run_pty,
    _helper_script,
    _RemoteHelper,
    parse_launch_output,
    remote_target_from_machines,
)
from lib.remote import ByteTransport, Exchanged, RemoteTarget, ssh_argv
from lib.queue import JobRequest, SQLiteJobQueue
from lib.qa_storage import links_for_lane
from tests.qa_support import REPO, SIGNATURE, STORE, FakeStorage
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_qa_brief import run_brief_block, run_exact_commit
from tests.test_qa_cloud import SHARED, Lab

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA",
    "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA",
    "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}
PACKED_WORKSPACE = "/home/<user>/.local/share/factory/qa-claude-work/checkouts/maxharris1__factory/main"
PACKED_TRUST_PROMPT = (
    "\x1b[1mAccessingworkspace:\x1b[0m\r\n"
    f"{PACKED_WORKSPACE}\r\n"
    "\x1b[1mQuicksafetycheck:Isthisaprojectyoucreatedoroneyoutrust?\x1b[0m\r\n"
    "1.Yes,Itrustthisfolder\r\n"
    "2.No,exit\r\n"
)
MEASURED_780_TRANSCRIPT = (
    "\x1b[2K\rCreated cloud session: Repository top-level files\r\n"
    "View: https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0\r\n"
    "Resume with: claude --teleport session_01Fy3jwSBohiKjUVSCVbDbid\r\n"
)


def _git(*args: object, cwd: Path | None = None) -> str:
    proc = subprocess.run(["git", *map(str, args)], cwd=cwd, env=GIT_ENV, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _source_repo(root: Path, branch: str = "main") -> tuple[Path, str]:
    source = root / "source"
    if not source.exists():
        _git("init", "-b", branch, source)
        (source / "README.md").write_text("base\n", encoding="utf-8")
        _git("add", ".", cwd=source)
        _git("commit", "-m", "base", cwd=source)
    return source, _git("rev-parse", branch, cwd=source)


def _write_fake_claude(bin_dir: Path, state_dir: Path, script_body: str | None = None) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "claude"
    if script_body is None:
        script_body = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys, time

state = pathlib.Path({str(state_dir)!r})
calls_file = state / "calls.jsonl"
mode_file = state / "mode.json"
mode = json.loads(mode_file.read_text(encoding="utf-8")) if mode_file.exists() else {{}}

argv = sys.argv[1:]
if argv == ["--version"]:
    if mode.get("version_fail"):
        sys.stderr.write(mode["version_fail"] + "\\n")
        sys.exit(1)
    print(mode.get("version", "2.1.323 (Claude Code)"))
    sys.exit(0)

cwd = os.getcwd()
try:
    branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, text=True).strip()
    remote = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=cwd, text=True).strip()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
except Exception:
    branch = remote = head = None

record = {{
    "argv": argv,
    "cwd": cwd,
    "branch": branch,
    "remote": remote,
    "head": head,
    "isatty": [sys.stdin.isatty(), sys.stdout.isatty(), sys.stderr.isatty()],
    "claude_config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
    "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY"),
    "oauth_token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"),
    "linear_api_key": os.environ.get("LINEAR_API_KEY"),
    "gh_token": os.environ.get("GH_TOKEN"),
    "aws_secret": os.environ.get("AWS_SECRET_ACCESS_KEY"),
}}
with calls_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")

if "-p" in argv and "--cloud" in argv:
    idx = argv.index("--cloud")
    sid = argv[idx + 1]
    if mode.get("stop_delay"):
        time.sleep(float(mode["stop_delay"]))
    if mode.get("stop_error"):
        err = mode["stop_error"]
        sys.stderr.write(err["text"] + "\\n")
        sys.exit(err.get("code", 1))
    owner = mode.get("session_config_dir")
    if owner and os.environ.get("CLAUDE_CONFIG_DIR") != owner:
        sys.stderr.write(f"Error: session {{sid}} not found\\n")
        sys.exit(1)
    if mode.get("stop_json_error"):
        print(json.dumps({{"ok": False, "error": mode["stop_json_error"]}}))
        sys.exit(0)
    print(json.dumps({{
        "ok": True,
        "session_id": sid,
        "url": f"https://claude.ai/code/{{sid}}?from=cli&m=0",
    }}))
    sys.exit(0)

if "--cloud" in argv:
    if not sys.stdout.isatty():
        sys.stderr.write(
            "Error: --cloud requires an interactive terminal.\\n"
            "Non-interactive invocations (piped stdout, --init-only, --sdk-url) run locally "
            "and would silently ignore --cloud. Drop --cloud, or run from a TTY.\\n"
        )
        sys.exit(1)
    if "--environment" in argv:
        env_val = argv[argv.index("--environment") + 1]
        if not env_val.startswith("ccpool_"):
            sys.stderr.write(f'--environment expects a self-hosted environment id (ccpool_...), got "{{env_val}}"\\n')
            sys.exit(1)
    if mode.get("launch_delay"):
        time.sleep(float(mode["launch_delay"]))
    if mode.get("stall_output"):
        sys.stdout.write(mode["stall_output"])
        sys.stdout.flush()
        time.sleep(30)
        sys.exit(124)
    if mode.get("trust_prompt") == "packed":
        sys.stdout.write({PACKED_TRUST_PROMPT!r}.replace({PACKED_WORKSPACE!r}, os.getcwd()))
        sys.stdout.flush()
        time.sleep(30)
        sys.exit(124)
    if mode.get("trust_prompt") == "split":
        packed = {PACKED_TRUST_PROMPT!r}.replace({PACKED_WORKSPACE!r}, os.getcwd())
        esc, rest = packed[0], packed[1:]
        marker = "Quicksafetycheck"
        at = rest.index(marker)
        chunks = [esc, rest[:at], rest[at:at + len(marker) // 2], rest[at + len(marker) // 2:]]
        for chunk in chunks:
            sys.stdout.write(chunk)
            sys.stdout.flush()
            time.sleep(0.05)
        time.sleep(30)
        sys.exit(124)
    if mode.get("trust_prompt"):
        sys.stdout.write(
            "\\x1b[1mAccessing workspace\\x1b[0m\\n"
            "Quick safety check: Is this a project you created or one you trust?\\n"
            "> 1. No, exit\\n"
            "  2. Yes, I trust this folder\\n"
        )
        sys.stdout.flush()
        time.sleep(30)
        sys.exit(124)
    if os.environ.get("CLAUDE_CONFIG_DIR") in mode.get("limited_config_dirs", []):
        sys.stderr.write("Error: usage limit reached\\n")
        sys.exit(1)
    if mode.get("launch_error"):
        err = mode["launch_error"]
        sys.stderr.write(err["text"] + "\\n")
        sys.exit(err.get("code", 1))
    counter_file = state / "counter"
    n = int(counter_file.read_text(encoding="utf-8")) + 1 if counter_file.exists() else 1
    counter_file.write_text(str(n), encoding="utf-8")
    sid = f"session_01TestClaude{{n:04d}}"
    url = f"https://claude.ai/code/{{sid}}?from=cli&m=0"
    if mode.get("ansi"):
        print(f"\\x1b[32mCreated cloud session:\\x1b[0m QA run {{n}}")
        print(f"\\x1b[36mView:\\x1b[0m {{url}}")
        print(f"Resume with: \\x1b[1mclaude --teleport {{sid}}\\x1b[0m")
    else:
        print("Created cloud session: " + mode.get("title", f"QA run {{n}}"))
        if mode.get("machine"):
            print(f"Machine: {{mode['machine']}}")
        print(f"View: {{url}}")
        print(f"Resume with: claude --teleport {{sid}}")
    sys.exit(0)

sys.stderr.write("unexpected args: " + " ".join(argv) + "\\n")
sys.exit(2)
"""
    exe.write_text(script_body, encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _runner(
    tmp_path: Path,
    *,
    source: Path | None = None,
    bin_dir: Path | None = None,
    config_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
    environments: EnvironmentMap | None = None,
    repo_url_template: str | None = None,
    launch_timeout: int = 30,
    run: RunCommand = _default_run,
    run_pty: RunPtyCommand = _default_run_pty,
    account_states: AccountStateReader | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[ClaudeCloudRunner, Path]:
    if source is None and repo_url_template is None:
        source, _ = _source_repo(tmp_path)
    state_dir = tmp_path / "cli-state"
    if bin_dir is None:
        bin_dir = tmp_path / "bin"
        _write_fake_claude(bin_dir, state_dir)
    if config_dir is None:
        config_dir = tmp_path / "claude-qa-config"
        config_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **GIT_ENV,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        **(extra_env or {}),
    }
    cfg = ClaudeCloudConfig(
        config_dir=config_dir,
        work_root=tmp_path / "work",
        repo_cache_root=tmp_path / "repos",
        claude_binary="claude",
        launch_timeout_seconds=launch_timeout,
        repo_url_template=repo_url_template or str(source),
        environments={"qa-prod": "ccpool_qa_prod_01", "qa-cleffy": "ccpool_qa_cleffy_01"}
        if environments is None
        else environments,
    )
    runner = ClaudeCloudRunner(
        cfg,
        home=tmp_path / "home",
        environ=env,
        run=run,
        run_pty=run_pty,
        account_states=account_states,
        clock=clock,
    )
    return runner, state_dir


def _lane(
    lane_id: str = "lane-1",
    *,
    brief: str = "# QA lane 1 brief\nUpload to https://bucket.invalid/result.json?up=SECRET_SIG_TOKEN\n",
    repo: str = "acme/widgets",
    base_ref: str = "main",
    environment: str = "qa-prod",
    model: str | None = "claude-sonnet-4-6",
) -> Lane:
    return Lane(
        lane_id=lane_id,
        brief=brief,
        repo=repo,
        base_ref=base_ref,
        environment_name=environment,
        model=model,
    )


def _runner_ignoring_synthetic_commits(runner: ClaudeCloudRunner) -> ClaudeCloudRunner:
    launch = runner.launch
    runner.launch = lambda lane: launch(replace(lane, commits=()))  # type: ignore[method-assign]
    return runner


def _calls(state_dir: Path) -> list[dict]:
    calls_file = state_dir / "calls.jsonl"
    if not calls_file.exists():
        return []
    return [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_claude_cloud_is_registered_and_accepted_by_factory_md_and_handoff() -> None:
    assert RUNNER_NAME in QA_RUNNERS
    assert RUNNER_NAME in qa_runners.registered()
    instance = qa_runners.create(RUNNER_NAME)
    assert isinstance(instance, ClaudeCloudRunner)

    text = (
        "---\n"
        "base_branch: main\n"
        "tickets: github\n"
        "builder: {harness: claude}\n"
        "reviewer: {harness: codex}\n"
        "review: {rounds: {low: 1, high: 3}, verify: none}\n"
        "ship: merge\n"
        "skills: [poteto-mode]\n"
        "qa:\n"
        "  enabled: true\n"
        "  runners: [claude-cloud]\n"
        "  claude_cloud:\n"
        "    environment: qa-prod\n"
        "    model: sonnet\n"
        "  profile: full-stack\n"
        "  lane: {boot: 'npm run dev', base_url: 'http://127.0.0.1:3000'}\n"
        "---\n"
    )
    cfg, findings = parse_factory_md(text, strict=True)
    assert findings == []
    assert cfg is not None and cfg.qa is not None
    assert cfg.qa.runners == (QaRunner("claude-cloud", "qa-prod", "sonnet"),)

    parsed = parse_comment(
        f"<!-- orch:v1 kind=qa from=grok-bot role=qa head={HEAD_SHA} result=PASS scope=full "
        "runner=claude-cloud arm=primary attempt=1 -->\n## QA result: PASS\n"
    )
    assert dict(parsed.fields)["runner"] == "claude-cloud"


def test_launch_runs_in_base_branch_checkout_with_pty_env_model_and_config_dir(tmp_path: Path) -> None:
    source, base_sha = _source_repo(tmp_path, branch="dev")
    config_dir = tmp_path / "qa-claude-home"
    config_dir.mkdir()
    secret_file = config_dir / "credentials.json"
    secret_file.write_text('{"token":"sk-ant-do-not-read-me"}\n', encoding="utf-8")
    secret_file.chmod(0o000)
    try:
        runner, state_dir = _runner(
            tmp_path,
            source=source,
            config_dir=config_dir,
            extra_env={
                "ANTHROPIC_API_KEY": "sk-ant-ambient-must-be-dropped",
                "CLAUDE_CODE_OAUTH_TOKEN": "oauth-ambient-must-be-dropped",
                "LINEAR_API_KEY": "lin_api_must_be_dropped",
                "GH_TOKEN": "ghp_must_be_dropped",
                "AWS_SECRET_ACCESS_KEY": "aws_secret_must_be_dropped",
            },
        )
        (state_dir / "mode.json").write_text(json.dumps({"ansi": True}), encoding="utf-8")
        lane = _lane(base_ref="dev", environment="qa-cleffy", model="claude-opus-4-7")

        launched = runner.launch(lane)
        assert launched.agent_id == "session_01TestClaude0001"
        assert launched.url == "https://claude.ai/code/session_01TestClaude0001?from=cli&m=0"
        assert runner.status(launched.agent_id) == "running"

        # Idempotent across in-memory call and a fresh restarted runner.
        assert runner.launch(lane) == launched
        fresh, _ = _runner(tmp_path, source=source, bin_dir=tmp_path / "bin", config_dir=config_dir)
        assert fresh.launch(lane) == launched

        calls = _calls(state_dir)
        assert len(calls) == 1
        call = calls[0]
        assert call["branch"] == "dev"
        assert call["head"] == base_sha
        assert call["remote"] == str(source)
        assert Path(call["cwd"]) == runner.checkout_path_for("acme/widgets", "dev")
        assert call["isatty"] == [True, True, True]
        assert call["claude_config_dir"] == str(config_dir)
        assert call["anthropic_api_key"] is None
        assert call["oauth_token"] is None
        assert call["linear_api_key"] is None
        assert call["gh_token"] is None
        assert call["aws_secret"] is None
        assert call["argv"] == [
            "--environment", "ccpool_qa_cleffy_01",
            "--model", "claude-opus-4-7",
            "--cloud", lane.brief,
        ]

        # Persisted markers must never contain brief text or signed upload links.
        for marker in (tmp_path / "work").rglob("*.json"):
            content = marker.read_text(encoding="utf-8")
            assert "SECRET_SIG_TOKEN" not in content
            assert "sk-ant-do-not-read-me" not in content
    finally:
        secret_file.chmod(0o600)


def test_environment_resolution_honors_claude_cli_ccpool_contract(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path)
    dedicated_env_dir = tmp_path / "claude-hosted-env"
    dedicated_env_dir.mkdir()
    runner, state_dir = _runner(
        tmp_path,
        source=source,
        environments={"hosted-qa": str(dedicated_env_dir)},
    )

    # 1. Direct ccpool_... id passes straight through to --environment.
    direct = runner.launch(_lane("lane-direct", environment="ccpool_direct_99", model=None))
    assert direct.agent_id == "session_01TestClaude0001"

    # 2. Dedicated /remote-env config directory launches without --environment and stops with the same config dir.
    hosted = runner.launch(_lane("lane-hosted", environment="hosted-qa", model=None))
    runner.stop(hosted.agent_id)

    # 3. Unmapped non-ccpool_ logical name fails closed instead of sending an invalid flag to claude.
    with pytest.raises(LaunchFailed, match="ccpool_"):
        runner.launch(_lane("lane-unmapped", environment="qa-unmapped", model=None))

    calls = _calls(state_dir)
    assert len(calls) == 3
    assert calls[0]["argv"][:2] == ["--environment", "ccpool_direct_99"]
    assert "--environment" not in calls[1]["argv"]
    assert calls[1]["claude_config_dir"] == str(dedicated_env_dir)
    assert calls[2]["argv"] == ["-p", "stop", "--cloud", hosted.agent_id, "--output-format", "json"]
    assert calls[2]["claude_config_dir"] == str(dedicated_env_dir)


def test_launch_refuses_model_params_before_any_cli_call(tmp_path: Path) -> None:
    calls: list[object] = []

    def record_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return _default_run(*args, **kwargs)  # type: ignore[arg-type]

    def record_run_pty(*args: object, **kwargs: object) -> object:
        calls.append(args)
        return _default_run_pty(*args, **kwargs)  # type: ignore[arg-type]

    runner, _state_dir = _runner(tmp_path, run=record_run, run_pty=record_run_pty)
    lane = replace(_lane(), model_params=(("effort", "high"),))
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(lane)
    assert claude_cloud.launch_failure_class(caught.value) == "config"
    with pytest.raises(LaunchFailed):
        runner.build_launch_argv(lane)
    assert calls == []

    runner.launch(_lane())
    calls.clear()
    with pytest.raises(LaunchFailed):
        runner.launch(lane)
    assert calls == []

    transport = _FakeTransport(reply=_ok_reply())
    remote_runner, _config_dir = _remote_runner(tmp_path / "remote", transport)
    with pytest.raises(LaunchFailed):
        remote_runner.launch(lane)
    assert transport.calls == []


def test_launch_omits_model_when_none_and_recovers_dirty_checkout_when_base_advances(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path, branch="main")
    runner, state_dir = _runner(tmp_path, source=source)

    first = runner.launch(_lane("lane-1", model=None))
    checkout = runner.checkout_path_for("acme/widgets", "main")
    # Introduce local drift on the same tracked file that advances upstream (f-6).
    (checkout / "README.md").write_text("dirty local drift\n", encoding="utf-8")
    (checkout / "untracked.tmp").write_text("junk\n", encoding="utf-8")

    (source / "README.md").write_text("updated upstream\n", encoding="utf-8")
    _git("add", ".", cwd=source)
    _git("commit", "-m", "advance base", cwd=source)
    new_sha = _git("rev-parse", "main", cwd=source)

    second = runner.launch(_lane("lane-2", model=None))
    assert second.agent_id != first.agent_id
    calls = _calls(state_dir)
    assert len(calls) == 2
    assert "--model" not in calls[0]["argv"]
    assert calls[1]["head"] == new_sha
    assert calls[0]["cwd"] == calls[1]["cwd"]
    assert (checkout / "README.md").read_text(encoding="utf-8") == "updated upstream\n"
    assert not (checkout / "untracked.tmp").exists()


def test_stop_queues_json_stop_message_and_second_stop_is_noop(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path, clock=itertools.count(100.0, 100.0).__next__)
    launched = runner.launch(_lane())

    runner.stop(launched.agent_id)
    assert runner.status(launched.agent_id) == "ended"
    # Second stop on an ended session raises nothing and does not invoke CLI again.
    runner.stop(launched.agent_id)
    assert runner.stop_reply(launched.agent_id) == StopReply("acknowledged", 100.0)

    calls = _calls(state_dir)
    assert len(calls) == 2
    stop_call = calls[1]
    assert stop_call["argv"] == ["-p", "stop", "--cloud", launched.agent_id, "--output-format", "json"]
    assert stop_call["claude_config_dir"] == str(tmp_path / "claude-qa-config")


def test_stop_treats_remote_already_ended_session_as_not_an_error(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    (state_dir / "mode.json").write_text(
        json.dumps({"stop_error": {"code": 1, "text": "Error: session session_01Ended has already ended"}}),
        encoding="utf-8",
    )
    runner.stop("session_01Ended")
    assert runner.status("session_01Ended") == "ended"


def test_stop_tls_certificate_expired_remains_retryable_until_delivery_succeeds(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path, clock=itertools.count(100.0, 100.0).__next__)
    launched = runner.launch(_lane())

    (state_dir / "mode.json").write_text(
        json.dumps({"stop_error": {"code": 1, "text": "TLS connection failed: certificate has expired"}}),
        encoding="utf-8",
    )
    with pytest.raises(RunnerOutage):
        runner.stop(launched.agent_id)
    assert runner.status(launched.agent_id) == "running"
    assert runner.stop_reply(launched.agent_id) == StopReply("unknown", 100.0)

    # Restore healthy CLI and retry stop: it must deliver the stop message and mark ended.
    (state_dir / "mode.json").write_text("{}", encoding="utf-8")
    runner.stop(launched.agent_id)
    assert runner.status(launched.agent_id) == "ended"
    assert runner.stop_reply(launched.agent_id) == StopReply("acknowledged", 200.0)

    stop_calls = [c for c in _calls(state_dir) if "-p" in c["argv"]]
    assert len(stop_calls) == 2


def _session_record(tmp_path: Path, agent_id: str) -> dict:
    return json.loads((tmp_path / "work" / "sessions" / f"{agent_id}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("mode", "reply_class", "error"),
    [
        ({}, "acknowledged", None),
        ({"stop_error": {"text": "Error: session {sid} has already ended"}}, "already-ended", None),
        ({"session_config_dir": "/other/account"}, "missing-session", None),
        ({"stop_error": {"text": "Error: usage limit reached"}}, "refused", UsageLimit),
        ({"stop_error": {"text": "Error: permission denied"}}, "refused", LaunchFailed),
        ({"stop_json_error": "stop rejected"}, "refused", LaunchFailed),
        ({"stop_error": {"text": "stop rejected"}}, "refused", LaunchFailed),
        ({"stop_error": {"text": "Error: Server rejected the stop request"}}, "refused", LaunchFailed),
        ({"stop_json_error": "Error: Server rejected the stop request"}, "refused", LaunchFailed),
        ({"stop_error": {"text": "TLS connection failed: certificate has expired"}}, "unknown", RunnerOutage),
        ({"stop_error": {"text": "Error: The connection was refused"}}, "unknown", LaunchFailed),
        ({"stop_error": {"text": "Error: SSL certificate problem: certificate rejected"}}, "unknown", LaunchFailed),
        ({"stop_error": {"text": "Error: something unexpected"}}, "unknown", LaunchFailed),
        ({"stop_json_error": "Error: something unexpected"}, "unknown", LaunchFailed),
    ],
)
def test_stop_reply_classifies_each_reply_through_the_fake_cli(
    tmp_path: Path, mode: dict, reply_class: str, error: type[Exception] | None
) -> None:
    runner, state_dir = _runner(tmp_path, clock=lambda: 1234.5)
    launched = runner.launch(_lane())
    (state_dir / "mode.json").write_text(json.dumps(mode).replace("{sid}", launched.agent_id), encoding="utf-8")

    with pytest.raises(error) if error else contextlib.nullcontext():
        runner.stop(launched.agent_id)

    confirmed = reply_class in CONFIRMED_STOP_REPLY_CLASSES
    record = _session_record(tmp_path, launched.agent_id)
    assert runner.stop_reply(launched.agent_id) == StopReply(reply_class, 1234.5)
    assert runner.status(launched.agent_id) == ("ended" if confirmed else "running")
    assert record["state"] == ("ended" if confirmed else "running")
    assert (record["stop_reply"], record["stop_observed_at"]) == (reply_class, 1234.5)
    assert len([call for call in _calls(state_dir) if "-p" in call["argv"]]) == 1


@pytest.mark.parametrize(
    ("mode", "reply_class", "error"),
    [
        ({"stop_error": {"text": "stop rejected"}}, "refused", LaunchFailed),
        ({"stop_json_error": "stop rejected"}, "refused", LaunchFailed),
        ({"stop_error": {"text": "Error: Server rejected the stop request"}}, "refused", LaunchFailed),
        ({"stop_json_error": "Error: Server rejected the stop request"}, "refused", LaunchFailed),
        ({"stop_error": {"text": "Error: The connection was refused"}}, "unknown", LaunchFailed),
        ({"stop_error": {"text": "Error: SSL certificate problem: certificate rejected"}}, "unknown", LaunchFailed),
        ({"stop_error": {"text": "Error: something unexpected"}}, "unknown", LaunchFailed),
        ({"stop_json_error": "Error: something unexpected"}, "unknown", LaunchFailed),
    ],
)
def test_stop_reply_separates_refusal_from_unknown_through_the_exec_helper(
    tmp_path: Path, mode: dict, reply_class: str, error: type[Exception]
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    runner = _ssh_runner(tmp_path, transport, clock=lambda: 5.0)
    launched = runner.launch(_lane())
    (bot_state / "mode.json").write_text(json.dumps(mode), encoding="utf-8")

    with pytest.raises(error):
        runner.stop(launched.agent_id)

    assert runner.stop_reply(launched.agent_id) == StopReply(reply_class, 5.0)
    assert runner.status(launched.agent_id) == "running"


@pytest.mark.parametrize("reconstruct", [False, True])
def test_stop_retains_a_refusal_across_an_inconclusive_retry(tmp_path: Path, reconstruct: bool) -> None:
    clock = itertools.count(100.0, 1.0).__next__
    runner, state_dir = _runner(tmp_path, clock=clock)
    launched = runner.launch(_lane())
    mode = state_dir / "mode.json"

    mode.write_text(json.dumps({"stop_error": {"text": "Error: permission denied"}}), encoding="utf-8")
    with pytest.raises(LaunchFailed):
        runner.stop(launched.agent_id)
    if reconstruct:
        runner, _ = _runner(tmp_path, clock=clock)

    mode.write_text(json.dumps({"stop_error": {"text": "TLS connection failed: certificate has expired"}}), encoding="utf-8")
    with pytest.raises(RunnerOutage):
        runner.stop(launched.agent_id)

    assert runner.stop_reply(launched.agent_id) == StopReply("refused", 100.0)
    assert _runner(tmp_path, clock=clock)[0].stop_reply(launched.agent_id) == StopReply("refused", 100.0)
    record = _session_record(tmp_path, launched.agent_id)
    assert (record["state"], record["stop_reply"], record["stop_observed_at"]) == ("running", "refused", 100.0)

    mode.write_text("{}", encoding="utf-8")
    runner.stop(launched.agent_id)
    assert runner.stop_reply(launched.agent_id) == StopReply("acknowledged", 102.0)


@pytest.mark.parametrize("reconstruct", [False, True])
@pytest.mark.parametrize(
    "first", ["Error: The connection was refused", "Error: SSL certificate problem: certificate rejected"]
)
def test_stop_keeps_a_transport_failure_unknown_across_a_retry(tmp_path: Path, first: str, reconstruct: bool) -> None:
    clock = itertools.count(100.0, 1.0).__next__
    runner, state_dir = _runner(tmp_path, clock=clock)
    launched = runner.launch(_lane())
    mode = state_dir / "mode.json"

    mode.write_text(json.dumps({"stop_error": {"text": first}}), encoding="utf-8")
    with pytest.raises(LaunchFailed):
        runner.stop(launched.agent_id)
    if reconstruct:
        runner, _ = _runner(tmp_path, clock=clock)

    mode.write_text(json.dumps({"stop_error": {"text": "Error: Connection refused"}}), encoding="utf-8")
    with pytest.raises(RunnerOutage):
        runner.stop(launched.agent_id)

    assert runner.stop_reply(launched.agent_id) == StopReply("unknown", 101.0)
    record = _session_record(tmp_path, launched.agent_id)
    assert (record["state"], record["stop_reply"], record["stop_observed_at"]) == ("running", "unknown", 101.0)


def test_stop_retains_a_refusal_remembered_only_in_memory_across_an_inconclusive_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, state_dir = _runner(tmp_path, clock=itertools.count(100.0, 1.0).__next__)
    launched = runner.launch(_lane())
    mode = state_dir / "mode.json"
    mode.write_text(json.dumps({"stop_error": {"text": "Error: permission denied"}}), encoding="utf-8")
    real_write = claude_cloud._write_json_atomic

    def fail_write(path: Path, payload: Mapping[str, object]) -> None:
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(claude_cloud, "_write_json_atomic", fail_write)
    with pytest.raises(LaunchFailed):
        runner.stop(launched.agent_id)
    monkeypatch.setattr(claude_cloud, "_write_json_atomic", real_write)

    mode.write_text(json.dumps({"stop_error": {"text": "TLS connection failed: certificate has expired"}}), encoding="utf-8")
    with pytest.raises(RunnerOutage):
        runner.stop(launched.agent_id)

    assert runner.stop_reply(launched.agent_id) == StopReply("refused", 100.0)
    assert _session_record(tmp_path, launched.agent_id)["stop_reply"] == "refused"


def test_stop_keeps_the_original_error_and_remembers_the_reply_when_the_marker_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, state_dir = _runner(tmp_path, clock=lambda: 77.0)
    launched = runner.launch(_lane())
    (state_dir / "mode.json").write_text(
        json.dumps({"stop_error": {"text": "TLS connection failed: certificate has expired"}}), encoding="utf-8"
    )

    def fail_write(path: Path, payload: Mapping[str, object]) -> None:
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(claude_cloud, "_write_json_atomic", fail_write)
    with pytest.raises(RunnerOutage, match="certificate has expired"):
        runner.stop(launched.agent_id)

    assert runner.status(launched.agent_id) == "running"
    assert "stop_reply" not in _session_record(tmp_path, launched.agent_id)
    assert runner.stop_reply(launched.agent_id) == StopReply("unknown", 77.0)


def test_stop_of_a_legacy_ended_marker_never_fabricates_a_stop_reply(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_legacy.json").write_text(
        json.dumps({"agent_id": "session_legacy", "state": "ended"}), encoding="utf-8"
    )

    runner.stop("session_legacy")

    assert _calls(state_dir) == []
    assert runner.stop_reply("session_legacy") is None
    assert _session_record(tmp_path, "session_legacy") == {"agent_id": "session_legacy", "state": "ended"}


@pytest.mark.parametrize(
    "fields",
    [
        {"stop_reply": "stopped", "stop_observed_at": 1.0},
        {"stop_reply": "acknowledged"},
        {"stop_observed_at": 1.0},
        {"stop_reply": "acknowledged", "stop_observed_at": float("nan")},
        {"stop_reply": "acknowledged", "stop_observed_at": True},
        {"stop_reply": "acknowledged", "stop_observed_at": "1.0"},
    ],
)
def test_stop_reply_reads_a_malformed_marker_as_absent(tmp_path: Path, fields: dict) -> None:
    runner, _ = _runner(tmp_path)
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_bad.json").write_text(
        json.dumps({"agent_id": "session_bad", "state": "ended", **fields}), encoding="utf-8"
    )
    assert runner.stop_reply("session_bad") is None


@pytest.mark.parametrize(
    ("text", "reply_class"),
    [
        ("stop rejected", "refused"),
        ("Error: stop request was denied", "refused"),
        ("Error: Server rejected the stop request", "refused"),
        ("Error: Server rejected stop", "refused"),
        ("Error: server denied the request", "refused"),
        ("Error: The server refused to stop the session", "refused"),
        ("Error: proxy rejected the connection", "unknown"),
        ("Error: peer refused the TLS handshake request", "unknown"),
        ("Error: access denied", "refused"),
        ("Error: you are not allowed to stop this session", "refused"),
        ("Error: 403 Forbidden", "refused"),
        ("Error: 401 Unauthorized", "refused"),
        ("Error: The connection was refused", "unknown"),
        ("Error: SSL certificate problem: certificate rejected", "unknown"),
        ("Error: connection denied by proxy", "unknown"),
        ("Error: Operation not permitted", "unknown"),
    ],
)
def test_stop_refusal_needs_a_request_or_access_decision(text: str, reply_class: str) -> None:
    assert claude_cloud._classify_stop_reply(1, "", text, under_launch_account=True)[0] == reply_class


def test_stop_reply_classes_are_bounded() -> None:
    assert STOP_REPLY_CLASSES == ("acknowledged", "already-ended", "missing-session", "refused", "unknown")
    assert CONFIRMED_STOP_REPLY_CLASSES == frozenset({"acknowledged", "already-ended", "missing-session"})
    with pytest.raises(ValueError):
        StopReply("stopped", 1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        StopReply("acknowledged", math.inf)


def test_silent_remote_exit_reclaims_lane_at_timeout_when_stop_sees_already_ended(
    tmp_path: Path,
) -> None:
    """Claude Code 2.1.322 has no non-interactive cloud status CLI command (#780):
    a lane whose remote session exits silently stays running on the local marker
    until qa.timeout_minutes, when stop() observes already-ended and releases the slot."""
    source, _ = _source_repo(tmp_path)
    runner, state_dir = _runner(
        tmp_path / "runner",
        source=source,
        environments={"full-stack": "ccpool_full_stack"},
    )
    lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud",))
    lab.fakes["claude-cloud"] = _runner_ignoring_synthetic_commits(runner)
    lab.worker = lab.new_worker()
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))

    # Launch the lane; the remote session then exits silently without uploading results.
    lab.tick(2)
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
    assert agent_id == "session_01TestClaude0001"
    assert runner.status(agent_id) == "running"
    (state_dir / "mode.json").write_text(
        json.dumps({"stop_error": {"code": 1, "text": f"Error: session {agent_id} has already ended"}}),
        encoding="utf-8",
    )

    # Before qa.timeout_minutes, status() stays running without polling a non-existent CLI command.
    lab.tick(7)
    assert lab.posted == {}
    assert runner.status(agent_id) == "running"
    assert [c for c in _calls(state_dir) if "-p" in c["argv"]] == []

    # Past qa.timeout_minutes, stop() treats already-ended as clean and releases the lane.
    lab.tick(4)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert runner.status(agent_id) == "ended"
    assert lab.header()["result"] == "BLOCKED"
    assert len([c for c in _calls(state_dir) if "-p" in c["argv"]]) == 1


@pytest.mark.parametrize(
    ("recorded_output", "expected_error"),
    [
        (
            "Error: You've hit your limit · resets 11pm (America/New_York)",
            UsageLimit,
        ),
        (
            "API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\",\"message\":\"Number of request tokens has exceeded your rate limit\"}}",
            UsageLimit,
        ),
        (
            "Error: Out of extra usage. Your usage limit has been reached.",
            UsageLimit,
        ),
        (
            "Unable to connect to API. Check your internet connection",
            RunnerOutage,
        ),
        (
            "Error: fetch failed: getaddrinfo ENOTFOUND api.anthropic.com",
            RunnerOutage,
        ),
        (
            "API Error: 529 {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}",
            RunnerOutage,
        ),
        (
            "Error: 503 Service Unavailable - upstream connect error or disconnect/reset before headers",
            RunnerOutage,
        ),
        (
            "Error: ECONNRESET connection reset by peer",
            RunnerOutage,
        ),
        (
            "Error: request to https://api.anthropic.com/response403/v1/messages failed: ECONNREFUSED",
            RunnerOutage,
        ),
        (
            "Error: --cloud requires an interactive terminal.\nNon-interactive invocations run locally.",
            LaunchFailed,
        ),
        (
            "Error: Not logged in · Please run /login (https://secret.invalid/upload?up=LEAK_ME)",
            LaunchFailed,
        ),
    ],
)
def test_recorded_cli_failures_map_to_runner_errors_without_leaking_urls(
    tmp_path: Path,
    recorded_output: str,
    expected_error: type[Exception],
) -> None:
    runner, state_dir = _runner(tmp_path)
    (state_dir / "mode.json").write_text(
        json.dumps({"launch_error": {"code": 1, "text": recorded_output}}),
        encoding="utf-8",
    )
    with pytest.raises(expected_error) as exc_info:
        runner.launch(_lane())
    assert "SECRET_SIG_TOKEN" not in str(exc_info.value)
    assert "LEAK_ME" not in str(exc_info.value)


def test_git_http_503_raises_runner_outage_and_triggers_coordinator_fallback(tmp_path: Path) -> None:
    class _Always503(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(503)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Always503)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        runner, _ = _runner(
            tmp_path / "runner",
            repo_url_template=f"http://127.0.0.1:{port}/{{repo}}.git",
            environments={"full-stack": "ccpool_full_stack"},
        )
        with pytest.raises(RunnerOutage):
            runner.launch(_lane(environment="full-stack"))

        lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud", "cursor-cloud"))
        lab.fakes["claude-cloud"] = runner
        lab.worker = lab.new_worker()
        lab.enqueue(ids=1)
        lab.tick(3)
        assert lab.header()["runner"] == "cursor-cloud"
        assert lab.header()["result"] == "PASS"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("repo_path", ["example", "response403", "HTTP404", "rate_limit_error"])
def test_git_empty_reply_raises_runner_outage_and_triggers_coordinator_fallback(tmp_path: Path, repo_path: str) -> None:
    class _EmptyReply(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _EmptyReply)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runner, _ = _runner(
            tmp_path / "runner",
            repo_url_template=f"http://127.0.0.1:{server.server_address[1]}/{repo_path}/{{repo}}.git",
            environments={"full-stack": "ccpool_full_stack"},
        )
        with pytest.raises(RunnerOutage):
            runner.launch(_lane(environment="full-stack"))

        lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud", "cursor-cloud"))
        lab.fakes["claude-cloud"] = runner
        lab.worker = lab.new_worker()
        lab.enqueue(ids=1)
        lab.tick(3)
        assert lab.header()["runner"] == "cursor-cloud"
        assert lab.header()["result"] == "PASS"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("fatal: unable to access 'https://repo.invalid/o/r.git/': Empty reply from server", RunnerOutage),
        ("fatal: unable to access 'https://repo.invalid/o/r.git/': Recv failure: Connection reset by peer", RunnerOutage),
        ("error: RPC failed; curl 18 transfer closed with outstanding read data remaining", RunnerOutage),
        ("fatal: unable to access 'https://repo.invalid/o/r.git/': The requested URL returned error: 429", RunnerOutage),
        ("fatal: unable to access 'https://repo.invalid/o/r.git/': The requested URL returned error: 403", LaunchFailed),
        ("fatal: unable to access 'https://repo.invalid/o/r.git/': The requested URL returned error: 400", LaunchFailed),
        ("fatal: unable to access 'https://repo.invalid/o/r.git/': The requested URL returned error: 408", RunnerOutage),
        ("fatal: unable to access 'https://qa-review.invalid/o/r.git/': CONNECT tunnel failed, response 403", LaunchFailed),
        ("fatal: unable to access 'https://qa-review.invalid/o/r.git/': CONNECT tunnel failed, response 407", LaunchFailed),
        ("fatal: unable to access 'https://qa-review.invalid/o/r.git/': CONNECT tunnel failed, response 429", RunnerOutage),
        ("fatal: unable to access 'https://qa-review.invalid/o/r.git/': CONNECT tunnel failed, response 502", RunnerOutage),
        (
            "fatal: unable to access 'https://qa-review.invalid/o/r.git/': Received HTTP code 403 from proxy after CONNECT",
            LaunchFailed,
        ),
        ("error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403", LaunchFailed),
        ("client_loop: send disconnect: Broken pipe", RunnerOutage),
        ("fatal: unable to access 'http://127.0.0.1:9/example/response403.git/': Empty reply from server", RunnerOutage),
        ("fatal: unable to access 'https://repo.invalid/HTTP404/r.git/': Connection reset by peer", RunnerOutage),
        ("fatal: repository 'https://repo.invalid/econnreset/r.git/' not found", LaunchFailed),
        ("fatal: 'acme/getaddrinfo.git' does not appear to be a git repository", LaunchFailed),
        ("fatal: unable to access 'https://repo.invalid/response502/r.git/': The requested URL returned error: 403", LaunchFailed),
    ],
)
def test_git_failure_classification(tmp_path: Path, stderr: str, expected: type[Exception]) -> None:
    def _fail(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 128, stdout="", stderr=stderr)

    runner = ClaudeCloudRunner(
        ClaudeCloudConfig(config_dir=None, work_root=tmp_path / "work", repo_cache_root=tmp_path / "repos"),
        home=tmp_path / "home",
        environ=GIT_ENV,
        run=_fail,
    )
    with pytest.raises(expected) as raised:
        runner._git_ok("fetch", "origin")
    assert type(raised.value) is expected


class _WorkerExit(BaseException):
    pass


def test_worker_exit_right_after_checkout_init_leaves_base_branch_usable(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path)
    exited = False

    def _exit_after_init(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal exited
        result = _default_run(argv, **kwargs)
        if "init" in argv and not exited:
            exited = True
            raise _WorkerExit
        return result

    runner, state_dir = _runner(tmp_path, source=source, run=_exit_after_init)
    with pytest.raises(_WorkerExit):
        runner.launch(_lane("lane-retried"))

    restarted, _ = _runner(tmp_path, source=source, bin_dir=tmp_path / "bin")
    restarted.launch(_lane("lane-retried"))
    restarted.launch(_lane("lane-next"))

    assert len(_calls(state_dir)) == 2
    assert _calls(state_dir)[-1]["head"] == _git("rev-parse", "main", cwd=source)


def test_checkout_without_origin_remote_heals_on_launch(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path)
    runner, state_dir = _runner(tmp_path, source=source)
    checkout = runner.checkout_path_for("acme/widgets", "main")
    checkout.parent.mkdir(parents=True)
    _git("init", "--quiet", str(checkout))

    runner.launch(_lane("lane-first"))
    runner.launch(_lane("lane-second"))

    assert len(_calls(state_dir)) == 2
    assert _calls(state_dir)[-1]["head"] == _git("rev-parse", "main", cwd=source)


def test_restart_adopts_session_when_only_session_marker_survived_crash(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path)
    runner, state_dir = _runner(tmp_path, source=source)
    lane = _lane("lane-crash-between-markers")

    # Simulate a crash right after the session marker was written and before the lane marker was written.
    first = runner.launch(lane)
    lane_marker = runner._lane_marker(lane.lane_id)
    assert lane_marker.exists()
    lane_marker.unlink()

    restarted, _ = _runner(tmp_path, source=source, bin_dir=tmp_path / "bin")
    adopted = restarted.launch(lane)
    assert adopted == first
    assert len(_calls(state_dir)) == 1
    assert restarted._lane_marker(lane.lane_id).exists()


def test_concurrent_same_lane_launches_return_single_session(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path)
    runner, state_dir = _runner(tmp_path, source=source)
    (state_dir / "mode.json").write_text(json.dumps({"launch_delay": 0.25}), encoding="utf-8")
    lane = _lane("lane-concurrent")

    results: list[object] = []
    barrier = threading.Barrier(2)

    def _call() -> None:
        barrier.wait()
        results.append(runner.launch(lane))

    threads = [threading.Thread(target=_call), threading.Thread(target=_call)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert len(results) == 2
    assert results[0] == results[1]
    assert len(_calls(state_dir)) == 1


def test_unaccepted_workspace_trust_prompt_fails_fast_as_launch_failed(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path, launch_timeout=15)
    (state_dir / "mode.json").write_text(json.dumps({"trust_prompt": True}), encoding="utf-8")

    with pytest.raises(LaunchFailed, match="workspace trust is not accepted") as caught:
        runner.launch(_lane())
    assert claude_cloud.launch_failure_class(caught.value) == "workspace-refused"


def test_packed_trust_prompt_text_is_detected() -> None:
    assert _looks_like_trust_prompt(PACKED_TRUST_PROMPT)


def test_packed_trust_prompt_from_fake_run_pty_fails_fast_as_launch_failed(tmp_path: Path) -> None:
    def fake_run_pty(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, PACKED_TRUST_PROMPT, "")

    runner, _ = _runner(tmp_path, launch_timeout=15, run_pty=fake_run_pty)
    started = time.monotonic()
    with pytest.raises(LaunchFailed, match="workspace trust is not accepted"):
        runner.launch(_lane())
    assert time.monotonic() - started < 10


def test_packed_trust_prompt_in_pty_fails_fast_before_launch_timeout(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path, launch_timeout=15)
    (state_dir / "mode.json").write_text(json.dumps({"trust_prompt": "packed"}), encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(LaunchFailed, match="workspace trust is not accepted"):
        runner.launch(_lane())
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("reader", ["local", "remote-helper"])
@pytest.mark.parametrize("trailer", ["", MEASURED_780_TRANSCRIPT], ids=["prompt-only", "session-banner"])
def test_trust_prompt_read_keeps_output_already_queued_behind_it(tmp_path: Path, reader: str, trailer: str) -> None:
    queued = " " * 3876 + PACKED_TRUST_PROMPT + trailer
    (tmp_path / "out").write_text(queued, encoding="utf-8")
    argv = ["cat", str(tmp_path / "out")]

    if reader == "local":
        with pytest.raises(claude_cloud._TrustPromptError) as local:
            _default_run_pty(argv, cwd=tmp_path, timeout=10)
        output = str(local.value)
    else:
        with pytest.raises(_claude_cloud_exec._TrustPromptDetected) as remote:
            _claude_cloud_exec._run_pty(argv, cwd=tmp_path, env=dict(os.environ), timeout=10)
        output = remote.value.output

    assert "".join(output.split()).endswith("".join(queued.split()))


@pytest.mark.parametrize(
    "workspace",
    [
        "/home/<user>/.local/share/factory/qa-claude-work/checkouts/acme__createdCloudSession/main",
        "/home/<user>/.local/share/factory/qa-claude-work/checkouts/acme__created\r\nCloudSession/main",
        "/home/<user>/.local/share/factory/qa-claude-work/checkouts/acme__widgets/createdCloudSession",
    ],
)
def test_packed_trust_prompt_is_detected_whatever_the_workspace_path_says(workspace: str) -> None:
    assert _looks_like_trust_prompt(PACKED_TRUST_PROMPT.replace(PACKED_WORKSPACE, workspace))


def test_packed_trust_prompt_for_a_checkout_named_like_the_success_message_fails_fast(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path, launch_timeout=15)
    (state_dir / "mode.json").write_text(json.dumps({"trust_prompt": "packed"}), encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(LaunchFailed, match="workspace trust is not accepted"):
        runner.launch(_lane(repo="acme/createdCloudSession", brief="QA fixture"))
    assert time.monotonic() - started < 10


def test_spaced_trust_prompt_text_is_detected() -> None:
    spaced = (
        "Quick safety check: Is this a project you created or one you trust?\n"
        "> 1. No, exit\n"
        "  2. Yes, I trust this folder\n"
    )
    assert _looks_like_trust_prompt(spaced)
    assert _looks_like_trust_prompt("\x1b[1m" + spaced.replace("\n", "\x1b[0m\r\n\x1b[1m") + "\x1b[0m")


def test_successful_launch_transcript_is_not_a_trust_prompt() -> None:
    assert not _looks_like_trust_prompt(MEASURED_780_TRANSCRIPT)
    assert not _looks_like_trust_prompt("".join(MEASURED_780_TRANSCRIPT.split()))


@pytest.mark.parametrize(
    "title",
    [
        "Quick safety checks for each project you create during setup",
        "Quick safety check: trust this folder",
        "Yes, I trust this folder; No, exit",
    ],
)
def test_launch_with_trust_prompt_words_in_the_title_succeeds(tmp_path: Path, title: str) -> None:
    runner, state_dir = _runner(tmp_path)
    (state_dir / "mode.json").write_text(json.dumps({"title": title}), encoding="utf-8")

    first = runner.launch(_lane(brief="QA fixture"))
    again = runner.launch(_lane(brief="QA fixture"))

    assert first.agent_id == "session_01TestClaude0001"
    assert again == first


@pytest.mark.parametrize(
    "output",
    [
        "Created cloud session: Quick safety checks for each project you create during setup\n"
        "View: https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0\n",
        "Createdcloudsession:Quicksafetycheck:trustthisfolder\n"
        "View:https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0\n",
        json.dumps(
            {
                "session_id": "session_01Fy3jwSBohiKjUVSCVbDbid",
                "url": "https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0",
                "title": "Quick safety check: Yes, I trust this folder / No, exit",
            }
        ),
    ],
)
def test_successful_launch_output_with_trust_words_in_the_title_is_not_a_trust_prompt(output: str) -> None:
    assert not _looks_like_trust_prompt(output)


def test_missing_config_dir_and_missing_binary_raise_expected_errors(tmp_path: Path) -> None:
    source, _ = _source_repo(tmp_path)
    no_cfg = ClaudeCloudRunner(
        ClaudeCloudConfig(
            config_dir=None,
            work_root=tmp_path / "work",
            repo_cache_root=tmp_path / "repos",
            repo_url_template=str(source),
            environments={"qa-prod": "ccpool_qa_prod_01"},
        ),
        home=tmp_path / "home",
        environ=GIT_ENV,
    )
    with pytest.raises(LaunchFailed, match=CONFIG_DIR_ENV) as caught:
        no_cfg.launch(_lane())
    assert claude_cloud.launch_failure_class(caught.value) == "config"
    with pytest.raises(LaunchFailed, match=CONFIG_DIR_ENV):
        no_cfg.ping()

    missing_bin = ClaudeCloudRunner(
        ClaudeCloudConfig(
            config_dir=tmp_path / "cfg",
            work_root=tmp_path / "work2",
            repo_cache_root=tmp_path / "repos2",
            claude_binary=str(tmp_path / "does-not-exist-claude"),
            repo_url_template=str(source),
            environments={"qa-prod": "ccpool_qa_prod_01"},
        ),
        home=tmp_path / "home",
        environ=GIT_ENV,
    )
    with pytest.raises(RunnerOutage, match="not installed"):
        missing_bin.launch(_lane("lane-missing-bin"))
    with pytest.raises(RunnerOutage, match="not installed"):
        missing_bin.ping()


def test_describe_reports_machine_or_unknown_and_ping_reports_version(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    assert runner.ping() == "2.1.323"

    first = runner.launch(_lane("lane-default-machine"))
    info = runner.describe(first.agent_id)
    assert info.machine == "unknown"
    assert info.version == "claude-2.1.323"

    (state_dir / "mode.json").write_text(json.dumps({"machine": "cloud-8cpu-32gb"}), encoding="utf-8")
    second = runner.launch(_lane("lane-named-machine"))
    assert runner.describe(second.agent_id).machine == "cloud-8cpu-32gb"


def test_parse_launch_output_matches_measured_780_transcript() -> None:
    launched, machine = parse_launch_output(MEASURED_780_TRANSCRIPT)
    assert launched.agent_id == "session_01Fy3jwSBohiKjUVSCVbDbid"
    assert launched.url == "https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0"
    assert machine == "unknown"


def test_refuses_protected_host_paths_and_credentialed_repo_urls(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    runner = ClaudeCloudRunner(
        ClaudeCloudConfig(
            config_dir=tmp_path / "cfg",
            work_root=home / ".ssh" / "qa",
            repo_cache_root=tmp_path / "repos",
            environments={"qa-prod": "ccpool_qa_prod_01"},
        ),
        home=home,
        environ=GIT_ENV,
    )
    with pytest.raises(LaunchFailed, match="protected directory"):
        runner.launch(_lane())

    cred_runner = ClaudeCloudRunner(
        ClaudeCloudConfig(
            config_dir=tmp_path / "cfg",
            work_root=tmp_path / "work",
            repo_cache_root=tmp_path / "repos",
            repo_url_template="https://token:secret@github.com/{repo}.git",
            environments={"qa-prod": "ccpool_qa_prod_01"},
        ),
        home=home,
        environ=GIT_ENV,
    )
    with pytest.raises(LaunchFailed, match="credentials"):
        cred_runner.launch(_lane())




def _smoke_orch(tmp_path: Path) -> Path:
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 30\n"
        "trusted_logins:\n  maxharris1: [grok-bot]\n"
        "projects:\n"
        "  - repo: acme/widgets\n"
        "    qa_storage:\n"
        "      bucket: factory-qa\n      region: us-east-1\n"
        "      access_key_env: QA_KEY\n      secret_key_env: QA_SECRET\n"
        f"      evidence_root: {evidence_root}\n"
        "      evidence_url: https://dash.test\n",
        encoding="utf-8",
    )
    return orch


def _smoke_config(tmp_path: Path) -> OrchConfig:
    config, findings = load_orch_yml(_smoke_orch(tmp_path))
    assert findings == []
    return config


def test_qa_smoke_checks_claude_cloud_runner_and_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _smoke_config(tmp_path)

    bin_dir = tmp_path / "bin"
    _write_fake_claude(bin_dir, tmp_path / "state")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    monkeypatch.delenv(CONFIG_DIR_ENV, raising=False)
    failed = {check.name: check for check in qa_smoke.run(config, "acme/widgets", "claude-cloud")}
    assert not failed["runner"].ok
    assert CONFIG_DIR_ENV in failed["runner"].detail

    cfg_dir = tmp_path / "claude-config"
    cfg_dir.mkdir()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(cfg_dir))
    passed = {check.name: check for check in qa_smoke.run(config, "acme/widgets", "claude-cloud")}
    assert all(check.ok for check in passed.values()), passed
    assert passed["runner"].detail == "claude-cloud 2.1.323"


class _CrashAfterRename(BaseException):
    pass


def _project_account(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    project_config = tmp_path / "project-claude-config"
    project_config.mkdir(exist_ok=True)
    return project_config, {"project": str(project_config)}


def _stop_accounts(state_dir: Path) -> list[str | None]:
    return [call["claude_config_dir"] for call in _calls(state_dir) if "-p" in call["argv"]]


def test_stop_after_crash_between_marker_writes_targets_the_launch_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, _ = _source_repo(tmp_path)
    project_config, environments = _project_account(tmp_path)
    runner, state_dir = _runner(tmp_path, source=source, environments=environments)
    lane = _lane("lane-crash-after-first-rename", environment="project")
    real_replace = os.replace

    def _crash_after_first_rename(src: str, dst: str) -> None:
        real_replace(src, dst)
        raise _CrashAfterRename

    monkeypatch.setattr(os, "replace", _crash_after_first_rename)
    with pytest.raises(_CrashAfterRename):
        runner.launch(lane)
    monkeypatch.setattr(os, "replace", real_replace)

    (state_dir / "mode.json").write_text(json.dumps({"session_config_dir": str(project_config)}), encoding="utf-8")
    restarted, _ = _runner(tmp_path, source=source, bin_dir=tmp_path / "bin", environments=environments)
    adopted = restarted.launch(lane)
    restarted.stop(adopted.agent_id)

    assert adopted.agent_id == "session_01TestClaude0001"
    assert _stop_accounts(state_dir) == [str(project_config)]
    assert restarted.status(adopted.agent_id) == "ended"


@pytest.mark.parametrize("lost", ["lane", "session"])
def test_adopted_lane_stops_under_the_launch_account_whichever_marker_survived(tmp_path: Path, lost: str) -> None:
    source, _ = _source_repo(tmp_path)
    project_config, environments = _project_account(tmp_path)
    runner, state_dir = _runner(tmp_path, source=source, environments=environments)
    lane = _lane(f"lane-lost-{lost}-marker", environment="project")
    first = runner.launch(lane)
    lost_marker = runner._lane_marker(lane.lane_id) if lost == "lane" else runner._session_marker(first.agent_id)
    lost_marker.unlink()

    (state_dir / "mode.json").write_text(json.dumps({"session_config_dir": str(project_config)}), encoding="utf-8")
    restarted, _ = _runner(tmp_path, source=source, bin_dir=tmp_path / "bin", environments=environments)
    adopted = restarted.launch(lane)
    restarted.stop(adopted.agent_id)

    assert adopted == first
    assert len([call for call in _calls(state_dir) if "-p" not in call["argv"]]) == 1
    assert _stop_accounts(state_dir) == [str(project_config)]
    assert restarted.status(adopted.agent_id) == "ended"


def test_stop_with_no_recorded_account_keeps_not_found_retryable(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    (state_dir / "mode.json").write_text(
        json.dumps({"session_config_dir": str(tmp_path / "some-other-account")}), encoding="utf-8"
    )

    with pytest.raises(LaunchFailed, match="not found"):
        runner.stop("session_01UnknownAccount")
    assert runner.status("session_01UnknownAccount") == "running"
    assert runner.stop_reply("session_01UnknownAccount").reply_class == "unknown"
    assert not (tmp_path / "work" / "sessions" / "session_01UnknownAccount.json").exists()


def test_launch_takes_the_session_id_from_link_and_resume_line_not_the_title(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    (state_dir / "mode.json").write_text(
        json.dumps({"title": "Fix claude --teleport retry behavior"}), encoding="utf-8"
    )

    launched = runner.launch(_lane())
    runner.stop(launched.agent_id)

    assert launched.agent_id == "session_01TestClaude0001"
    assert launched.url == "https://claude.ai/code/session_01TestClaude0001?from=cli&m=0"
    assert [call["argv"][3] for call in _calls(state_dir) if "-p" in call["argv"]] == ["session_01TestClaude0001"]


@pytest.mark.parametrize(
    "output",
    [
        "Created cloud session: see View: https://claude.ai/code/session_title\n"
        "View: https://claude.ai/code/session_real?from=cli&m=0\n"
        "Resume with: claude --teleport session_real\n",
        "Created cloud session: try Resume with: claude --teleport session_title\n"
        "View: https://claude.ai/code/session_real?from=cli&m=0\n"
        "Resume with: claude --teleport session_real\n",
    ],
)
def test_parse_launch_output_ignores_session_lookalikes_in_the_title(output: str) -> None:
    launched, _ = parse_launch_output(output)
    assert launched == qa_runners.Launched(
        agent_id="session_real", url="https://claude.ai/code/session_real?from=cli&m=0"
    )


@pytest.mark.parametrize(
    "output",
    [
        "Created cloud session: QA\n"
        "View: https://claude.ai/code/session_one?from=cli&m=0\n"
        "Resume with: claude --teleport session_two\n",
        json.dumps({"session_id": "session_two", "url": "https://claude.ai/code/session_one?from=cli&m=0"}),
    ],
)
def test_parse_launch_output_refuses_a_link_and_id_that_disagree(output: str) -> None:
    with pytest.raises(LaunchFailed, match="disagree"):
        parse_launch_output(output)


@pytest.mark.parametrize(
    "ssh_error",
    [
        "ssh: Could not resolve hostname repo.invalid: Name or service not known",
        "ssh: Could not resolve hostname repo.invalid: nodename nor servname provided, or not known",
        "ssh: connect to host repo.invalid port 22: Operation timed out",
        "ssh: connect to host repo.invalid port 22: No route to host",
        "kex_exchange_identification: Connection closed by remote host",
    ],
)
def test_git_ssh_network_failure_raises_runner_outage_and_falls_back(tmp_path: Path, ssh_error: str) -> None:
    fake_ssh = tmp_path / "fake-ssh"
    fake_ssh.write_text(f"#!/bin/sh\necho {json.dumps(ssh_error)} >&2\necho 'fatal: Could not read from remote repository.' >&2\nexit 255\n")
    fake_ssh.chmod(0o755)
    runner, _ = _runner(
        tmp_path / "runner",
        repo_url_template="ssh://git@repo.invalid/{repo}.git",
        environments={"full-stack": "ccpool_full_stack"},
        extra_env={"GIT_SSH_COMMAND": str(fake_ssh)},
    )
    with pytest.raises(RunnerOutage):
        runner.launch(_lane(environment="full-stack"))

    lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lab.fakes["claude-cloud"] = runner
    lab.worker = lab.new_worker()
    lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.header()["runner"] == "cursor-cloud"
    assert lab.header()["result"] == "PASS"


@pytest.mark.parametrize("status", [401, 403, 404])
def test_git_http_access_denial_is_launch_failed_without_runner_backoff(tmp_path: Path, status: int) -> None:
    class _Deny(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Deny)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runner, _ = _runner(
            tmp_path / "runner",
            repo_url_template=f"http://127.0.0.1:{server.server_address[1]}/{{repo}}.git",
            environments={"full-stack": "ccpool_full_stack"},
            extra_env={"GIT_TERMINAL_PROMPT": "0"},
        )
        with pytest.raises(LaunchFailed):
            runner.launch(_lane(environment="full-stack"))

        lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud",))
        lab.fakes["claude-cloud"] = runner
        lab.worker = lab.new_worker()
        lab.enqueue(ids=1)
        lab.tick(3)
        assert lab.run.rows("SELECT runner FROM qa_runner_backoff") == []
        assert [row[3:5] for row in lab.lanes()] == [("gap", "launch-failed:LaunchFailed")]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status", [403, 407])
def test_git_proxy_connect_denial_is_launch_failed_without_runner_backoff(tmp_path: Path, status: int) -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.05)
    port = listener.getsockname()[1]
    requests: list[bytes] = []
    stopping = threading.Event()

    def _serve() -> None:
        while not stopping.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(1.0)
                data = b""
                while b"\r\n\r\n" not in data:
                    try:
                        chunk = conn.recv(4096)
                    except (TimeoutError, OSError):
                        break
                    if not chunk:
                        break
                    data += chunk
                if data:
                    requests.append(data)
                    with contextlib.suppress(OSError):
                        conn.sendall(f"HTTP/1.1 {status} Denied\r\nContent-Length: 0\r\n\r\n".encode())

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        runner, _ = _runner(
            tmp_path / "runner",
            repo_url_template="https://qa-review.invalid/{repo}.git",
            environments={"full-stack": "ccpool_full_stack"},
            extra_env={"https_proxy": f"http://127.0.0.1:{port}", "GIT_TERMINAL_PROMPT": "0"},
        )
        with pytest.raises(LaunchFailed):
            runner.launch(_lane(environment="full-stack"))
        assert any(r.startswith(b"CONNECT qa-review.invalid:443 ") for r in requests), "git tunnelled through the proxy"

        lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud",))
        lab.fakes["claude-cloud"] = runner
        lab.worker = lab.new_worker()
        lab.enqueue(ids=1)
        lab.tick(3)
        assert lab.run.rows("SELECT runner FROM qa_runner_backoff") == []
        assert [row[3:5] for row in lab.lanes()] == [("gap", "launch-failed:LaunchFailed")]
    finally:
        stopping.set()
        listener.close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_git_ssh_permission_denied_is_launch_failed(tmp_path: Path) -> None:
    fake_ssh = tmp_path / "fake-ssh"
    fake_ssh.write_text(
        "#!/bin/sh\necho 'git@repo.invalid: Permission denied (publickey).' >&2\n"
        "echo 'fatal: Could not read from remote repository.' >&2\nexit 255\n"
    )
    fake_ssh.chmod(0o755)
    runner, _ = _runner(
        tmp_path / "runner",
        repo_url_template="ssh://git@repo.invalid/{repo}.git",
        environments={"full-stack": "ccpool_full_stack"},
        extra_env={"GIT_SSH_COMMAND": str(fake_ssh)},
    )
    with pytest.raises(LaunchFailed):
        runner.launch(_lane(environment="full-stack"))


@pytest.mark.parametrize(("old", "new"), [("release", "release/current"), ("release/current", "release")])
def test_launch_works_on_a_base_branch_renamed_upstream(tmp_path: Path, old: str, new: str) -> None:
    source, _ = _source_repo(tmp_path, branch=old)
    runner, state_dir = _runner(tmp_path, source=source)
    runner.launch(_lane("lane-before-rename", base_ref=old))
    _git("branch", "-m", old, new, cwd=source)

    runner.launch(_lane("lane-after-rename", base_ref=new))

    assert _calls(state_dir)[-1]["branch"] == new
    assert _calls(state_dir)[-1]["head"] == _git("rev-parse", new, cwd=source)


# --- Issue #1701 follow-ups from #1669 ---------------------------------------


def test_reused_checkout_removes_nested_git_repository_before_next_launch(tmp_path: Path) -> None:
    """f-6: git clean -ffdx removes untracked nested git repositories inside disposable checkouts."""
    source, _ = _source_repo(tmp_path)
    runner, state_dir = _runner(tmp_path, source=source)
    lane1 = _lane("lane-nested-1")
    runner.launch(lane1)
    checkout = runner.checkout_path_for(lane1.repo, lane1.base_ref)

    # Clone a nested git repo inside the disposable checkout between launches.
    nested = checkout / "old-project"
    _git("clone", str(source), str(nested))
    assert (nested / ".git").is_dir()

    runner.launch(_lane("lane-nested-2"))
    assert not nested.exists()
    assert _git("status", "--porcelain", cwd=checkout) == ""
    assert len([c for c in _calls(state_dir) if "--cloud" in c["argv"] and "-p" not in c["argv"]]) == 2




def test_tag_only_base_ref_fails_as_missing_branch_without_launching(tmp_path: Path) -> None:
    """f-11: a remote tag named `release` without a `refs/heads/release` branch fails before launch."""
    source, _ = _source_repo(tmp_path, branch="main")
    _git("tag", "release", cwd=source)
    runner, state_dir = _runner(tmp_path, source=source)

    with pytest.raises(LaunchFailed):
        runner.launch(_lane("lane-tag-only", base_ref="release"))
    assert _calls(state_dir) == []


def test_concurrent_stop_across_two_runner_instances_queues_one_message(tmp_path: Path) -> None:
    """f-12: two runner instances stopping the same session concurrently send only one stop CLI call."""
    source, _ = _source_repo(tmp_path)
    runner_a, state_dir = _runner(tmp_path, source=source)
    runner_b = ClaudeCloudRunner(runner_a.config, home=tmp_path / "home", environ=runner_a._environ)
    launched = runner_a.launch(_lane("lane-concurrent-stop"))

    (state_dir / "mode.json").write_text(json.dumps({"stop_delay": 0.4}), encoding="utf-8")
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def _call_stop(r: ClaudeCloudRunner) -> None:
        try:
            barrier.wait(timeout=5)
            r.stop(launched.agent_id)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_call_stop, args=(runner_a,))
    t2 = threading.Thread(target=_call_stop, args=(runner_b,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors
    assert runner_a.status(launched.agent_id) == "ended"
    assert runner_b.status(launched.agent_id) == "ended"
    stop_calls = [c for c in _calls(state_dir) if "-p" in c["argv"]]
    assert len(stop_calls) == 1


def test_empty_reply_from_url_containing_response403_raises_runner_outage_and_falls_back(
    tmp_path: Path,
) -> None:
    """f-3 (r4 variant): a repo path containing `response403` must not mask an empty-reply outage."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.05)
    port = listener.getsockname()[1]
    stopping = threading.Event()

    def _serve() -> None:
        while not stopping.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(1.0)
                with contextlib.suppress(OSError, TimeoutError):
                    conn.recv(4096)
                # Close immediately without headers -> curl/git reports Empty reply from server.

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        runner, _ = _runner(
            tmp_path / "runner",
            repo_url_template=f"http://127.0.0.1:{port}/example/response403.git",
            environments={"full-stack": "ccpool_full_stack"},
        )
        lane = _lane("lane-response403", repo="example/response403", environment="full-stack")
        with pytest.raises(RunnerOutage):
            runner.launch(lane)

        lab = Lab(tmp_path / "lab", lanes=1, runners=("claude-cloud", "cursor-cloud"))
        lab.fakes["claude-cloud"] = runner
        lab.worker = lab.new_worker()
        lab.enqueue(ids=1)
        lab.tick(3)
        assert lab.header()["runner"] == "cursor-cloud"
        assert lab.header()["result"] == "PASS"
    finally:
        stopping.set()
        listener.close()
        thread.join(timeout=2)
        assert not thread.is_alive()


# --- Issue #1731 follow-ups from #1730 ---------------------------------------


def test_sha_named_remote_branch_launches_at_branch_tip(tmp_path: Path) -> None:
    """f-1: a configured remote branch whose name is a 40-char SHA launches at that branch's tip."""
    source, commit1 = _source_repo(tmp_path, branch="main")
    (source / "second.txt").write_text("second\n", encoding="utf-8")
    _git("add", "second.txt", cwd=source)
    _git("commit", "-m", "second", cwd=source)
    commit2 = _git("rev-parse", "HEAD", cwd=source)
    assert commit1 != commit2

    # Name a branch after commit1's full lowercase SHA and point it at commit2.
    _git("branch", commit1, commit2, cwd=source)
    runner, state_dir = _runner(tmp_path, source=source)

    runner.launch(_lane("lane-sha-branch", base_ref=commit1))
    call = _calls(state_dir)[-1]
    assert call["head"] == commit2
    assert call["branch"] == commit1

    # Once that branch is deleted, passing commit1 still falls back to detached HEAD at commit1.
    _git("branch", "-D", commit1, cwd=source)
    runner.launch(_lane("lane-raw-sha", base_ref=commit1))
    detached_call = _calls(state_dir)[-1]
    assert detached_call["head"] == commit1
    assert detached_call["branch"] == "HEAD"


def test_missing_session_marker_recovery_preserves_stop_acknowledged_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f-2: stopping a session while missing-marker recovery is paused keeps `ended` and sends one stop."""
    source, _ = _source_repo(tmp_path)
    runner_a, state_dir = _runner(tmp_path, source=source)
    lane = _lane("lane-recover-race-1")
    launched = runner_a.launch(lane)

    session_marker = runner_a._session_marker(launched.agent_id)
    assert session_marker.exists()
    session_marker.unlink()

    runner_b = ClaudeCloudRunner(runner_a.config, home=tmp_path / "home", environ=runner_a._environ)
    runner_c = ClaudeCloudRunner(runner_a.config, home=tmp_path / "home", environ=runner_a._environ)

    entered = threading.Event()
    proceed = threading.Event()
    orig_session_lock = runner_b._session_lock

    def paused_session_lock(agent_id: str) -> Path:
        entered.set()
        assert proceed.wait(timeout=5)
        return orig_session_lock(agent_id)

    monkeypatch.setattr(runner_b, "_session_lock", paused_session_lock)

    recovered: list[Launched] = []
    errors: list[BaseException] = []

    def _recover() -> None:
        try:
            recovered.append(runner_b.launch(lane))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=_recover)
    t.start()
    assert entered.wait(timeout=5)

    # Stop the session by ID while runner_b is paused right before acquiring the session lock.
    runner_c.stop(launched.agent_id)
    assert runner_c.status(launched.agent_id) == "ended"

    proceed.set()
    t.join(timeout=10)
    assert not errors
    assert recovered == [launched]
    assert runner_b.status(launched.agent_id) == "ended"
    assert runner_c.status(launched.agent_id) == "ended"

    # Calling stop again on the recovered ID must be a no-op (still 1 stop CLI call total).
    runner_b.stop(recovered[0].agent_id)
    stop_calls = [c for c in _calls(state_dir) if "-p" in c["argv"]]
    assert len(stop_calls) == 1


def test_missing_session_marker_recovery_serializes_against_concurrent_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f-2: holding the session lock during missing-marker write serializes concurrent stop."""
    from lib.qa_runners import claude_cloud

    source, _ = _source_repo(tmp_path)
    runner_a, state_dir = _runner(tmp_path, source=source)
    lane = _lane("lane-recover-race-2")
    launched = runner_a.launch(lane)

    session_marker = runner_a._session_marker(launched.agent_id)
    session_marker.unlink()

    runner_b = ClaudeCloudRunner(runner_a.config, home=tmp_path / "home", environ=runner_a._environ)
    runner_c = ClaudeCloudRunner(runner_a.config, home=tmp_path / "home", environ=runner_a._environ)

    entered = threading.Event()
    proceed = threading.Event()
    orig_write = claude_cloud._write_json_if_absent

    def paused_write(path: Path, data: Mapping[str, object]) -> bool:
        if path == session_marker:
            entered.set()
            assert proceed.wait(timeout=5)
        return orig_write(path, data)

    monkeypatch.setattr(claude_cloud, "_write_json_if_absent", paused_write)

    errors: list[BaseException] = []
    stop_done = threading.Event()

    def _recover() -> None:
        try:
            runner_b.launch(lane)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def _stop() -> None:
        try:
            runner_c.stop(launched.agent_id)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            stop_done.set()

    t_rec = threading.Thread(target=_recover)
    t_rec.start()
    assert entered.wait(timeout=5)

    t_stop = threading.Thread(target=_stop)
    t_stop.start()
    # stop() must wait for recovery's session lock rather than racing ahead of it.
    assert not stop_done.wait(timeout=0.2)

    proceed.set()
    t_rec.join(timeout=10)
    t_stop.join(timeout=10)
    assert not errors
    assert runner_b.status(launched.agent_id) == "ended"
    assert runner_c.status(launched.agent_id) == "ended"

    runner_b.stop(launched.agent_id)
    stop_calls = [c for c in _calls(state_dir) if "-p" in c["argv"]]
    assert len(stop_calls) == 1


# --- Issue #1848 follow-up from #1835 ----------------------------------------


def test_sha_branch_probe_http_404_on_warm_cache_does_not_fallback_to_raw_sha(tmp_path: Path) -> None:
    """f-1: a 404 on the 40-char SHA branch probe raises LaunchFailed immediately with no second fetch."""
    source, commit1 = _source_repo(tmp_path, branch="main")
    (source / "second.txt").write_text("second\n", encoding="utf-8")
    _git("add", "second.txt", cwd=source)
    _git("commit", "-m", "second", cwd=source)
    commit2 = _git("rev-parse", "HEAD", cwd=source)
    _git("branch", commit1, commit2, cwd=source)

    # Warm the bare repo cache first so the next launch goes straight to `fetch origin`.
    warm_runner, _ = _runner(tmp_path, source=source)
    warm_runner.launch(_lane("lane-warm-cache", base_ref=commit1))

    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.05)
    port = listener.getsockname()[1]
    requests: list[bytes] = []
    stopping = threading.Event()

    def _serve() -> None:
        while not stopping.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(1.0)
                data = b""
                while b"\r\n\r\n" not in data:
                    try:
                        chunk = conn.recv(4096)
                    except (TimeoutError, OSError):
                        break
                    if not chunk:
                        break
                    data += chunk
                if data:
                    requests.append(data)
                    # First request returns 404; any spurious fallback fetch would hit 503 (RunnerOutage).
                    status = "404 Not Found" if len(requests) == 1 else "503 Service Unavailable"
                    with contextlib.suppress(OSError):
                        conn.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode())

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        http_runner = ClaudeCloudRunner(
            ClaudeCloudConfig(
                config_dir=warm_runner.config.config_dir,
                work_root=warm_runner.config.work_root,
                repo_cache_root=warm_runner.config.repo_cache_root,
                claude_binary=warm_runner.config.claude_binary,
                repo_url_template=f"http://127.0.0.1:{port}/{{repo}}.git",
                environments=warm_runner.config.environments,
            ),
            home=tmp_path / "home",
            environ={**warm_runner._environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        with pytest.raises(LaunchFailed):
            http_runner.launch(_lane("lane-404-no-fallback", base_ref=commit1))
        assert len(requests) == 1
    finally:
        stopping.set()
        listener.close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize(
    "stderr_msg",
    [
        "ERROR: Repository not found.\nfatal: Could not read from remote repository.",
        "remote: GitLab: You are not allowed to download code from this project.\nfatal: Could not read from remote repository.",
        "remote: rate limit exceeded (429)\nfatal: Could not read from remote repository.",
        "fatal: protocol error: bad pack header",
        "remote: fatal: couldn't find remote ref refs/heads/{sha}\nfatal: Could not read from remote repository.",
    ],
    ids=["repo-not-found", "gitlab-denied", "ssh-429", "protocol-error", "spoofed-remote-sideband"],
)
def test_sha_branch_probe_non_missing_ref_error_never_falls_back_to_raw_sha(
    tmp_path: Path, stderr_msg: str
) -> None:
    """f-1: unrecognized SSH/protocol/sideband errors on a warm cache never trigger a raw-SHA fallback fetch."""
    source, commit1 = _source_repo(tmp_path, branch="main")
    (source / "second.txt").write_text("second\n", encoding="utf-8")
    _git("add", "second.txt", cwd=source)
    _git("commit", "-m", "second", cwd=source)
    commit2 = _git("rev-parse", "HEAD", cwd=source)
    _git("branch", commit1, commit2, cwd=source)

    warm_runner, _ = _runner(tmp_path, source=source)
    warm_runner.launch(_lane("lane-warm-ssh", base_ref=commit1))

    call_log = tmp_path / "ssh-calls.log"
    fake_ssh = tmp_path / "fake-ssh"
    rendered = stderr_msg.format(sha=commit1)
    fake_ssh.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{call_log}"\n'
        "cat <<'EOF' >&2\n"
        f"{rendered}\n"
        "EOF\n"
        "exit 128\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    fetch_argvs: list[list[str]] = []

    def _recording_run(argv, **kwargs):
        if len(argv) >= 2 and argv[1] == "fetch":
            fetch_argvs.append(list(argv))
        return _default_run(argv, **kwargs)

    ssh_runner = ClaudeCloudRunner(
        ClaudeCloudConfig(
            config_dir=warm_runner.config.config_dir,
            work_root=warm_runner.config.work_root,
            repo_cache_root=warm_runner.config.repo_cache_root,
            claude_binary=warm_runner.config.claude_binary,
            repo_url_template="ssh://git@repo.invalid/{repo}.git",
            environments=warm_runner.config.environments,
        ),
        run=_recording_run,
        home=tmp_path / "home",
        environ={**warm_runner._environ, "GIT_SSH_COMMAND": str(fake_ssh)},
    )
    with pytest.raises((LaunchFailed, RunnerOutage)):
        ssh_runner.launch(_lane("lane-ssh-no-fallback", base_ref=commit1))
    assert len(fetch_argvs) == 1
    assert any(arg.startswith(f"+refs/heads/{commit1}:") for arg in fetch_argvs[0])
    upload_pack_calls = [
        line for line in call_log.read_text(encoding="utf-8").splitlines() if "git-upload-pack" in line
    ]
    assert len(upload_pack_calls) == 1
BOT_TARGET = BotSshTarget("pc", "pc-wsl-claude-bot", "claude-bot", "/home/claude-bot/factory-work")
MACHINES_PC = """\
orch_host: pc
devices:
  - name: pc
    tailscale_name: pc-wsl-bots.example.ts.net
    slot_max: 10
    harnesses:
{harnesses}
    workdir_root: /home/{{bot}}/factory-work
    ssh_alias: {alias}
    factory_root: /home/{{bot}}/factory
"""


class _FakeTransport:
    def __init__(
        self,
        *,
        reply: Exchanged | None = None,
        environ: Mapping[str, str] | None = None,
        home: Path | None = None,
    ) -> None:
        self.reply = reply
        self.environ = environ
        self.home = home
        self.calls: list[tuple[list[str], bytes, float]] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        raise AssertionError("the helper channel exchanges bytes")

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        self.calls.append((list(argv), input, timeout))
        if self.reply is not None:
            return self.reply
        reply = _claude_cloud_exec.dispatch(json.loads(input), environ=self.environ, home=self.home)
        return Exchanged(0, b"profile noise\n" + json.dumps(reply).encode() + b"\n", "")


def _ok_reply(version: str = "2.1.323") -> Exchanged:
    body = {"ok": True, "returncode": 0, "stdout": f"{version} (Claude Code)\n", "stderr": "", "version": version}
    return Exchanged(0, (json.dumps(body) + "\n").encode(), "")


def _remote_runner(
    tmp_path: Path, transport: ByteTransport, *, remote: Callable[[], BotSshTarget | None] = lambda: BOT_TARGET
) -> tuple[ClaudeCloudRunner, Path]:
    config_dir = tmp_path / "bot-home" / ".claude-qa"
    cfg = ClaudeCloudConfig(config_dir=config_dir, work_root=tmp_path / "work", repo_cache_root=tmp_path / "repos")
    runner = ClaudeCloudRunner(cfg, home=tmp_path / "home", environ={}, remote=remote, transport=transport)
    return runner, config_dir


def _dispatching_transport(tmp_path: Path) -> _FakeTransport:
    bin_dir = tmp_path / "bot-bin"
    _write_fake_claude(bin_dir, tmp_path / "bot-state")
    environ = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path / "bot-home")}
    return _FakeTransport(environ=environ, home=tmp_path / "bot-home")


def _machines(tmp_path: Path, *, harnesses: str = "      claude: claude-bot", alias: str = "pc-wsl-{bot}") -> MachinesConfig:
    path = tmp_path / "machines.yml"
    path.write_text(MACHINES_PC.format(harnesses=harnesses, alias=alias), encoding="utf-8")
    cfg, findings = load_machines_yml(path, overlay=False)
    assert cfg is not None, findings
    return cfg


def test_fake_transport_is_a_byte_transport() -> None:
    assert isinstance(_FakeTransport(), ByteTransport)


def test_remote_target_from_machines_resolves_the_claude_bot_ssh_path(tmp_path: Path) -> None:
    cfg = _machines(tmp_path)
    assert remote_target_from_machines(cfg, current_user="factory") == BOT_TARGET
    assert BOT_TARGET.label == "claude-bot@pc-wsl-claude-bot"


def test_remote_target_is_none_when_already_the_bot_or_no_claude_harness(tmp_path: Path) -> None:
    assert remote_target_from_machines(_machines(tmp_path), current_user="claude-bot") is None
    no_claude = _machines(tmp_path, harnesses="      codex: codex-bot")
    assert remote_target_from_machines(no_claude, current_user="factory") is None


def _local_machines(tmp_path: Path) -> MachinesConfig:
    path = tmp_path / "machines.yml"
    path.write_text(
        "orch_host: here\n"
        "devices:\n"
        "  - name: here\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses:\n"
        "      claude: claude-bot\n",
        encoding="utf-8",
    )
    cfg, findings = load_machines_yml(path, overlay=False)
    assert cfg is not None, findings
    return cfg


def test_remote_target_is_none_when_orch_host_is_local(tmp_path: Path) -> None:
    assert remote_target_from_machines(_local_machines(tmp_path), current_user="factory") is None


def test_remote_target_with_placeholder_alias_fails_naming_the_field() -> None:
    device = Device(
        name="pc",
        slot_max=10,
        harnesses={"claude": "claude-bot"},
        tailscale_name="pc.example.ts.net",
        workdir_root="/home/{bot}/factory-work",
        ssh_alias="REPLACE_WITH_PC_SSH_ALIAS",
    )
    cfg = MachinesConfig(devices=(device,), orch_host="pc")
    with pytest.raises(LaunchFailed, match=r"pc.*ssh_alias"):
        remote_target_from_machines(cfg, current_user="factory")


def test_bot_ssh_target_refuses_an_option_like_alias() -> None:
    with pytest.raises(LaunchFailed):
        BotSshTarget("pc", "-oProxyCommand=x", "claude-bot", "/home/claude-bot/factory-work")


def test_remote_ping_reads_the_bot_version_over_the_ssh_helper(tmp_path: Path) -> None:
    transport = _dispatching_transport(tmp_path)
    runner, config_dir = _remote_runner(tmp_path, transport)
    assert not config_dir.exists()

    assert runner.ping() == "2.1.323"

    assert len(transport.calls) == 1
    argv, stdin, _timeout = transport.calls[0]
    request = json.loads(stdin)
    assert request["op"] == "version"
    assert request["config_dir"] == str(config_dir)
    assert argv == BOT_TARGET.argv(_helper_script())
    expected = ssh_argv(
        RemoteTarget("pc", "pc-wsl-claude-bot", "claude-bot", BOT_TARGET.workdir_root, job_id="qa-claude"),
        _helper_script(),
    )
    assert argv == expected
    assert argv[0] == "ssh"
    assert argv[argv.index("-l") + 1] == "claude-bot"
    assert argv[argv.index("--") + 1] == "pc-wsl-claude-bot"
    assert argv[-1] == _helper_script()
    assert not any(str(config_dir) in part for part in argv)


def test_remote_ping_never_builds_a_local_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("SSH mode must not build a local claude environment")

    monkeypatch.setattr(claude_cloud, "account_environ", _forbidden)
    runner, _config_dir = _remote_runner(tmp_path, _FakeTransport(reply=_ok_reply()))
    assert runner.ping() == "2.1.323"


def test_remote_ping_never_touches_the_config_dir_on_the_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, config_dir = _remote_runner(tmp_path, _FakeTransport(reply=_ok_reply()))
    sentinel = str(config_dir)
    touched: list[tuple[str, str]] = []

    def _make_spy(fn: Callable[..., object], name: str) -> Callable[..., object]:
        def _spy(*args: object, **kwargs: object) -> object:
            candidate = args[0] if args else kwargs.get("path", kwargs.get("file"))
            if isinstance(candidate, (str, bytes, os.PathLike)):
                text = os.fsdecode(candidate)
                if text == sentinel or text.startswith(sentinel + os.sep):
                    touched.append((name, text))
            return fn(*args, **kwargs)

        return _spy

    for target, attr in ((os, "stat"), (os, "lstat"), (os, "open"), (os, "listdir"), (os, "scandir"), (builtins, "open")):
        monkeypatch.setattr(target, attr, _make_spy(getattr(target, attr), f"{target.__name__}.{attr}"))

    assert runner.ping() == "2.1.323"
    monkeypatch.undo()
    assert touched == []


def test_remote_describe_reports_the_bot_version(tmp_path: Path) -> None:
    runner, _config_dir = _remote_runner(tmp_path, _dispatching_transport(tmp_path))
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_remote01.json").write_text(
        json.dumps({"agent_id": "session_remote01", "machine": "cloud-8cpu", "state": "running"}), encoding="utf-8"
    )
    info = runner.describe("session_remote01")
    assert info.version == "claude-2.1.323"
    assert info.machine == "cloud-8cpu"


def test_remote_target_resolves_lazily_and_is_not_cached_on_failure(tmp_path: Path) -> None:
    calls: list[int] = []

    def _broken() -> BotSshTarget | None:
        calls.append(1)
        raise LaunchFailed("machines.yml device pc has no ssh_alias")

    transport = _FakeTransport(reply=_ok_reply())
    runner, _config_dir = _remote_runner(tmp_path, transport, remote=_broken)
    assert calls == []
    for _ in range(2):
        with pytest.raises(LaunchFailed, match="ssh_alias"):
            runner.ping()
    assert len(calls) == 2
    assert transport.calls == []


def _reply(kind: str, **extra: object) -> Exchanged:
    body = {"ok": False, "kind": kind, "error": f"{kind} happened", **extra}
    return Exchanged(0, (json.dumps(body) + "\n").encode(), "")


REMOTE_FAILURES = [
    pytest.param(Exchanged(255, b"", "timed out after 30 seconds", timed_out=True), RunnerOutage, id="ssh-timeout"),
    pytest.param(Exchanged(255, b"", "claude-bot@pc: Permission denied (publickey)."), LaunchFailed, id="ssh-denied"),
    pytest.param(Exchanged(255, b"", "Host key verification failed."), LaunchFailed, id="ssh-host-key"),
    pytest.param(
        Exchanged(255, b"", "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"), LaunchFailed, id="ssh-host-changed"
    ),
    pytest.param(
        Exchanged(255, b"", "Received disconnect: Too many authentication failures"), LaunchFailed, id="ssh-too-many"
    ),
    pytest.param(
        Exchanged(255, b"", "No supported authentication methods available"), LaunchFailed, id="ssh-no-methods"
    ),
    pytest.param(Exchanged(255, b"", "ssh: connect to host pc port 22: Connection refused"), RunnerOutage, id="ssh-refused"),
    pytest.param(Exchanged(127, b"", "bash: line 1: python3: command not found"), LaunchFailed, id="no-python3"),
    pytest.param(Exchanged(0, b'{"ok": true}\nnot json\n', ""), LaunchFailed, id="non-json-last-line"),
    pytest.param(Exchanged(0, b"", ""), LaunchFailed, id="empty-stdout"),
    pytest.param(
        _reply("cli_error", returncode=1, stdout="", stderr="claude: not logged in"), RunnerOutage, id="cli_error"
    ),
    pytest.param(_reply("trust_prompt", checkout="/home/claude-bot/qa/main"), LaunchFailed, id="trust_prompt"),
    pytest.param(_reply("timeout"), RunnerOutage, id="timeout"),
    pytest.param(_reply("not_found"), RunnerOutage, id="not_found"),
    pytest.param(_reply("os_error"), RunnerOutage, id="os_error"),
    pytest.param(_reply("git_timeout", subcommand="fetch"), RunnerOutage, id="git_timeout"),
    pytest.param(
        _reply("git_error", subcommand="fetch", returncode=128, stdout="", stderr="fatal: unable to access: 503"),
        RunnerOutage,
        id="git_error-outage",
    ),
    pytest.param(
        _reply("git_error", subcommand="fetch", returncode=128, stdout="", stderr="Permission denied (publickey)."),
        LaunchFailed,
        id="git_error-denied",
    ),
    pytest.param(_reply("git_not_found", subcommand="clone"), LaunchFailed, id="git_not_found"),
    pytest.param(_reply("git_os_error", subcommand="clone"), LaunchFailed, id="git_os_error"),
    pytest.param(_reply("invalid_request"), LaunchFailed, id="invalid_request"),
    pytest.param(_reply("brand_new_kind"), LaunchFailed, id="unknown-kind"),
]


@pytest.mark.parametrize(("reply", "expected"), REMOTE_FAILURES)
def test_remote_ping_classifies_ssh_and_helper_failures(
    tmp_path: Path, reply: Exchanged, expected: type[Exception]
) -> None:
    runner, _config_dir = _remote_runner(tmp_path, _FakeTransport(reply=reply))
    with pytest.raises(expected) as caught:
        runner.ping()
    assert type(caught.value) is expected
    if b"cli_error" not in reply.stdout:
        assert BOT_TARGET.label in str(caught.value)


def test_trust_prompt_reply_names_the_checkout() -> None:
    helper = _RemoteHelper(BOT_TARGET, _FakeTransport(reply=_reply("trust_prompt", checkout="/home/claude-bot/qa/main")))
    with pytest.raises(LaunchFailed, match="/home/claude-bot/qa/main"):
        helper.run(_claude_cloud_exec.VersionRequest(), timeout=5)


def test_helper_script_runs_the_exec_helper_under_the_login_shell() -> None:
    script = _helper_script()
    assert len(script.encode()) < 120_000
    words = shlex.split(script)
    assert words[:5] == ["exec", "bash", "-lc", 'echo; exec python3 -I -S -c "$1"', "orch-job"]
    assert words[-1] == Path(_claude_cloud_exec.__file__).read_text(encoding="utf-8")


def test_helper_script_refuses_a_source_over_the_argument_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    big = tmp_path / "big_helper.py"
    big.write_text("#" * 130_000 + "\n", encoding="utf-8")
    monkeypatch.setattr(claude_cloud, "_HELPER_SOURCE", big)
    with pytest.raises(LaunchFailed):
        _helper_script()


def test_helper_script_answers_a_version_request_end_to_end(tmp_path: Path) -> None:
    fake = _write_fake_claude(tmp_path / "bin", tmp_path / "state")
    proc = subprocess.run(
        ["bash", "-c", _helper_script()],
        input=json.dumps({"op": "version", "claude_binary": str(fake)}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    last = [line for line in proc.stdout.splitlines() if line.strip()][-1]
    reply = json.loads(last)
    assert reply["ok"] is True
    assert reply["version"] == "2.1.323"


def _write_path_recording_claude(bin_dir: Path, path_log: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "claude"
    exe.write_text(f'#!/bin/sh\nprintf "%s" "$PATH" > {shlex.quote(str(path_log))}\necho "2.1.400 (Claude Code)"\n')
    exe.chmod(0o755)


@pytest.mark.parametrize(
    "request_fields",
    [{"op": "version"}, {"op": "stop", "agent_id": "session_01abc"}],
    ids=["version", "stop"],
)
def test_bare_claude_resolves_from_home_local_bin_under_a_non_login_path(
    tmp_path: Path, request_fields: dict[str, str]
) -> None:
    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    path_log = tmp_path / "child-path"
    _write_path_recording_claude(user_bin, path_log)
    reply = _claude_cloud_exec.dispatch(
        {**request_fields, "claude_binary": "claude"},
        environ={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        home=home,
    )
    assert reply["ok"] is True, reply
    assert path_log.read_text().split(os.pathsep) == ["/usr/bin", "/bin", str(user_bin)]


def test_bare_claude_missing_from_path_and_home_local_bin_is_not_found(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    reply = _claude_cloud_exec.dispatch(
        {"op": "version", "claude_binary": "claude"},
        environ={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        home=home,
    )
    assert reply["kind"] == "not_found", reply


def test_explicit_claude_path_runs_as_given_and_is_not_found_when_missing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    explicit_bin = tmp_path / "opt" / "bin"
    path_log = tmp_path / "child-path"
    _write_path_recording_claude(explicit_bin, path_log)
    _write_path_recording_claude(home / ".local" / "bin", tmp_path / "unused")
    environ = {"HOME": str(home), "PATH": "/usr/bin:/bin"}

    found = _claude_cloud_exec.dispatch(
        {"op": "version", "claude_binary": str(explicit_bin / "claude")}, environ=environ, home=home
    )
    assert found["version"] == "2.1.400", found
    assert path_log.read_text() == "/usr/bin:/bin"

    missing = _claude_cloud_exec.dispatch(
        {"op": "version", "claude_binary": str(tmp_path / "missing" / "claude")}, environ=environ, home=home
    )
    assert missing["kind"] == "not_found", missing
    assert not (tmp_path / "unused").exists()


class _LoginShellTransport:
    def __init__(self, env: Mapping[str, str]) -> None:
        self.env = dict(env)
        self.stdout = b""

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        raise AssertionError("the helper channel exchanges bytes")

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        proc = subprocess.run(
            ["/bin/sh", "-c", argv[-1]], input=input, capture_output=True, timeout=timeout, env=self.env, check=False
        )
        self.stdout = proc.stdout
        return Exchanged(proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace"))


@pytest.mark.parametrize("profile_output", ["build host", "build host\n"])
def test_remote_ping_reads_the_reply_after_unended_login_profile_output(tmp_path: Path, profile_output: str) -> None:
    bot_home = tmp_path / "bot-home"
    system_bin = bot_home / "system-bin"
    system_bin.mkdir(parents=True)
    (system_bin / "python3").symlink_to(sys.executable)
    bin_dir = bot_home / "bin"
    _write_fake_claude(bin_dir, tmp_path / "bot-state")
    bash = bin_dir / "bash"
    bash.write_text(
        "#!/bin/sh\n"
        'export PATH="$HOME/system-bin"\n'
        'export BASH_ENV="$HOME/.bash_profile"\n'
        'exec /bin/bash --noprofile --norc "$@"\n',
        encoding="utf-8",
    )
    bash.chmod(0o755)
    (bot_home / ".bash_profile").write_text(
        'export PATH="$HOME/bin:$PATH"\n'
        f"printf %s {shlex.quote(profile_output)}\n",
        encoding="utf-8",
    )
    transport = _LoginShellTransport({"HOME": str(bot_home), "PATH": str(bin_dir)})
    runner, _config_dir = _remote_runner(tmp_path, transport)
    assert runner.ping() == "2.1.323"
    assert transport.stdout.startswith(profile_output.encode() + b"\n{")


def _bot_target(tmp_path: Path) -> BotSshTarget:
    return BotSshTarget("pc", "pc-wsl-claude-bot", "claude-bot", str(tmp_path / "bot-work"))


def _bot_transport(tmp_path: Path, account: str = "bot") -> tuple[_FakeTransport, Path]:
    bin_dir = tmp_path / f"{account}-bin"
    state_dir = tmp_path / f"{account}-state"
    _write_fake_claude(bin_dir, state_dir)
    environ = {
        **GIT_ENV,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path / f"{account}-home"),
    }
    return _FakeTransport(environ=environ, home=tmp_path / f"{account}-home"), state_dir


class _CannedOpTransport:
    def __init__(self, replies: Mapping[str, Mapping[str, object]]) -> None:
        self.replies = replies
        self.calls: list[tuple[list[str], bytes, float]] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> int:
        raise AssertionError("the helper channel exchanges bytes")

    def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        self.calls.append((list(argv), input, timeout))
        body = self.replies[json.loads(input)["op"]]
        return Exchanged(0, (json.dumps(body) + "\n").encode(), "")


def _ssh_runner(
    tmp_path: Path,
    transport: ByteTransport,
    *,
    target: BotSshTarget | None = None,
    config_dir: Path | None = None,
    environments: EnvironmentMap | None = None,
    launch_timeout: int = 240,
    clock: Callable[[], float] = time.time,
) -> ClaudeCloudRunner:
    source, _ = _source_repo(tmp_path)
    bot = target or _bot_target(tmp_path)
    cfg = ClaudeCloudConfig(
        config_dir=config_dir or tmp_path / "bot-home" / ".claude-qa",
        work_root=tmp_path / "work",
        repo_cache_root=tmp_path / "repos",
        repo_url_template=str(source),
        environments={"qa-prod": "ccpool_qa_prod_01"} if environments is None else environments,
        launch_timeout_seconds=launch_timeout,
    )
    return ClaudeCloudRunner(
        cfg, home=tmp_path / "home", environ={}, remote=lambda: bot, transport=transport, clock=clock
    )


def _requests(transport: _FakeTransport | _CannedOpTransport, op: str) -> list[dict]:
    return [req for req in (json.loads(stdin) for _argv, stdin, _t in transport.calls) if req["op"] == op]


BOT_CHECKOUT = "/home/claude-bot/factory-work/qa-claude/checkouts/acme__widgets/main"
CANNED_OK = {
    "launch": {"ok": True, "returncode": 0, "output": MEASURED_780_TRANSCRIPT, "checkout": BOT_CHECKOUT},
    "stop": {"ok": True, "returncode": 0, "stdout": json.dumps({"ok": True}), "stderr": ""},
}


def test_bot_ssh_target_derives_the_bot_work_root_and_repo_cache(tmp_path: Path) -> None:
    target = _bot_target(tmp_path)
    assert target.work_root == f"{tmp_path / 'bot-work'}/qa-claude"
    assert target.repo_cache == f"{tmp_path / 'bot-work'}/qa-claude/repos"


def test_remote_launch_and_stop_round_trip_through_the_exec_helper(tmp_path: Path) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    runner = _ssh_runner(tmp_path, transport, target=target)
    lane = _lane()

    launched = runner.launch(lane)

    assert launched.agent_id == "session_01TestClaude0001"
    bot_checkout = (tmp_path / "bot-work" / "qa-claude" / "checkouts" / "acme__widgets" / "main").resolve()
    launch_calls = [c for c in _calls(bot_state) if "-p" not in c["argv"]]
    assert len(launch_calls) == 1
    assert Path(launch_calls[0]["cwd"]).resolve() == bot_checkout
    assert (tmp_path / "bot-work" / "qa-claude" / "repos" / "acme__widgets.git").is_dir()
    assert not (tmp_path / "repos").exists()
    assert not (tmp_path / "work" / "checkouts").exists()

    session = json.loads((tmp_path / "work" / "sessions" / f"{launched.agent_id}.json").read_text(encoding="utf-8"))
    lane_marker = json.loads(next((tmp_path / "work" / "lanes").glob("*.json")).read_text(encoding="utf-8"))
    for record in (session, lane_marker):
        assert record["host"] == target.label
        assert record["checkout"] == str(bot_checkout)
    assert runner.status(launched.agent_id) == "running"

    assert runner.launch(lane) == launched
    fresh = _ssh_runner(tmp_path, transport, target=target)
    assert fresh.launch(lane) == launched
    assert len(_requests(transport, "launch")) == 1

    fresh.stop(launched.agent_id)
    assert fresh.status(launched.agent_id) == "ended"
    [stop_request] = _requests(transport, "stop")
    assert stop_request["checkout"] == str(bot_checkout)
    assert stop_request["config_dir"] == _requests(transport, "launch")[0]["accounts"][0]["config_dir"]

    fresh.stop(launched.agent_id)
    assert len(_requests(transport, "stop")) == 1


@pytest.mark.parametrize(
    ("host", "expected_checkout"),
    [("claude-bot@old-host", None), ("claude-bot@pc-wsl-claude-bot", BOT_CHECKOUT)],
)
def test_remote_stop_sends_the_checkout_only_for_a_session_launched_on_that_host(
    tmp_path: Path, host: str, expected_checkout: str | None
) -> None:
    transport = _CannedOpTransport(CANNED_OK)
    runner = _ssh_runner(tmp_path, transport)
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_remote01.json").write_text(
        json.dumps(
            {
                "agent_id": "session_remote01",
                "checkout": BOT_CHECKOUT,
                "config_dir": "/home/claude-bot/.claude-qa",
                "host": host,
                "state": "running",
            }
        ),
        encoding="utf-8",
    )

    runner.stop("session_remote01")

    [request] = _requests(transport, "stop")
    assert request["checkout"] == expected_checkout
    own_config = str(tmp_path / "bot-home" / ".claude-qa")
    assert request["config_dir"] == ("/home/claude-bot/.claude-qa" if expected_checkout else own_config)
    assert runner.status("session_remote01") == "ended"


def test_remote_launch_and_stop_carry_the_brief_only_in_stdin(tmp_path: Path) -> None:
    transport, _bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    runner = _ssh_runner(tmp_path, transport, target=target)
    lane = _lane()

    runner.stop(runner.launch(lane).agent_id)

    assert {json.loads(stdin)["op"] for _argv, stdin, _t in transport.calls} == {"launch", "stop"}
    for argv, _stdin, _timeout in transport.calls:
        assert argv == target.argv(_helper_script())
        for part in argv:
            assert lane.brief not in part
            assert "SECRET_SIG_TOKEN" not in part
            assert "bucket.invalid" not in part
    assert _requests(transport, "launch")[0]["brief"] == lane.brief


@pytest.mark.parametrize(
    ("environments", "lane_environment", "sentinel"),
    [
        pytest.param(None, "qa-prod", None, id="config-dir"),
        pytest.param(
            {"hosted-qa": "/nonexistent/bot/.claude-hosted"},
            "hosted-qa",
            "/nonexistent/bot/.claude-hosted",
            id="environment-config-dir",
        ),
    ],
)
def test_remote_launch_and_stop_never_touch_the_config_dir_or_build_a_local_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environments: dict[str, str] | None,
    lane_environment: str,
    sentinel: str | None,
) -> None:
    config_dir = tmp_path / "absent" / ".claude-qa"
    expected = sentinel or str(config_dir)
    transport = _CannedOpTransport(CANNED_OK)
    runner = _ssh_runner(tmp_path, transport, config_dir=config_dir, environments=environments)
    touched: list[tuple[str, str]] = []

    def _forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("SSH mode must not build a local claude environment")

    def _make_spy(fn: Callable[..., object], name: str) -> Callable[..., object]:
        def _spy(*args: object, **kwargs: object) -> object:
            candidate = args[0] if args else kwargs.get("path", kwargs.get("file"))
            if isinstance(candidate, (str, bytes, os.PathLike)):
                text = os.fsdecode(candidate)
                if text == expected or text.startswith(expected + os.sep):
                    touched.append((name, text))
            return fn(*args, **kwargs)

        return _spy

    monkeypatch.setattr(claude_cloud, "account_environ", _forbidden)
    for target, attr in ((os, "stat"), (os, "lstat"), (os, "open"), (os, "listdir"), (os, "scandir"), (builtins, "open")):
        monkeypatch.setattr(target, attr, _make_spy(getattr(target, attr), f"{target.__name__}.{attr}"))

    launched = runner.launch(_lane(environment=lane_environment))
    runner.stop(launched.agent_id)
    monkeypatch.undo()

    assert touched == []
    assert launched.agent_id == "session_01Fy3jwSBohiKjUVSCVbDbid"
    assert runner.status(launched.agent_id) == "ended"
    assert _requests(transport, "launch")[0]["accounts"][0]["config_dir"] == expected
    assert _requests(transport, "stop")[0]["config_dir"] == expected
    assert not (tmp_path / "repos").exists()


@pytest.mark.parametrize(
    ("op_replies", "expected"),
    [
        pytest.param(
            {"launch": {"ok": False, "kind": "trust_prompt", "error": "trust", "checkout": BOT_CHECKOUT}},
            LaunchFailed,
            id="launch-trust-prompt",
        ),
        pytest.param(
            {
                "launch": {
                    "ok": False,
                    "kind": "cli_error",
                    "error": "claude --cloud failed",
                    "returncode": 1,
                    "output": "Error: Claude usage limit reached. Your limit will reset at 5pm.",
                    "checkout": BOT_CHECKOUT,
                }
            },
            UsageLimit,
            id="launch-usage-limit",
        ),
        pytest.param(
            {
                "launch": {
                    "ok": True,
                    "returncode": 0,
                    "output": json.dumps({"ok": False, "error": "rate limit"}),
                    "checkout": BOT_CHECKOUT,
                }
            },
            UsageLimit,
            id="launch-json-error",
        ),
    ],
)
def test_remote_launch_failures_classify_like_local_ones(
    tmp_path: Path, op_replies: Mapping[str, Mapping[str, object]], expected: type[Exception]
) -> None:
    runner = _ssh_runner(tmp_path, _CannedOpTransport(op_replies))
    with pytest.raises(expected) as caught:
        runner.launch(_lane())
    assert type(caught.value) is expected
    if expected is LaunchFailed:
        assert BOT_CHECKOUT in str(caught.value)
    assert not (tmp_path / "work" / "sessions").exists() or not list((tmp_path / "work" / "sessions").glob("*.json"))


def test_remote_stop_of_an_already_ended_session_marks_it_ended(tmp_path: Path) -> None:
    transport = _CannedOpTransport(
        {
            "stop": {
                "ok": False,
                "kind": "cli_error",
                "error": "claude stop failed",
                "returncode": 1,
                "stdout": "",
                "stderr": "Error: session session_remote01 has already ended",
            }
        }
    )
    runner = _ssh_runner(tmp_path, transport)
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_remote01.json").write_text(
        json.dumps(
            {
                "agent_id": "session_remote01",
                "config_dir": "/home/claude-bot/.claude-qa",
                "host": _bot_target(tmp_path).label,
                "state": "running",
            }
        ),
        encoding="utf-8",
    )

    runner.stop("session_remote01")

    assert runner.status("session_remote01") == "ended"


def _cli_error(stderr: str) -> dict[str, object]:
    return {"ok": False, "kind": "cli_error", "error": "claude stop failed", "returncode": 1, "stdout": "", "stderr": stderr}


@pytest.mark.parametrize(
    ("reply", "reply_class", "error"),
    [
        (CANNED_OK["stop"], "acknowledged", None),
        (_cli_error("Error: session session_remote01 has already ended"), "already-ended", None),
        (_cli_error("Error: session session_remote01 not found"), "missing-session", None),
        (_cli_error("Error: usage limit reached"), "refused", UsageLimit),
        (_cli_error("stop rejected"), "refused", LaunchFailed),
        (_cli_error("Error: Server rejected the stop request"), "refused", LaunchFailed),
        (_cli_error("Error: The connection was refused"), "unknown", LaunchFailed),
        (_cli_error("Error: SSL certificate problem: certificate rejected"), "unknown", LaunchFailed),
        (_cli_error("Error: something unexpected"), "unknown", LaunchFailed),
        (_cli_error("TLS connection failed: certificate has expired"), "unknown", RunnerOutage),
    ],
)
def test_stop_reply_classifies_each_reply_through_the_remote_helper(
    tmp_path: Path, reply: dict, reply_class: str, error: type[Exception] | None
) -> None:
    transport = _CannedOpTransport({"stop": reply})
    runner = _ssh_runner(tmp_path, transport, clock=lambda: 42.0)
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_remote01.json").write_text(
        json.dumps(
            {
                "agent_id": "session_remote01",
                "config_dir": "/home/claude-bot/.claude-qa",
                "host": _bot_target(tmp_path).label,
                "state": "running",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(error) if error else contextlib.nullcontext():
        runner.stop("session_remote01")

    assert runner.stop_reply("session_remote01") == StopReply(reply_class, 42.0)
    assert runner.status("session_remote01") == ("ended" if reply_class in CONFIRMED_STOP_REPLY_CLASSES else "running")
    assert len(_requests(transport, "stop")) == 1


def test_remote_stop_reply_round_trips_through_the_exec_helper(tmp_path: Path) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    runner = _ssh_runner(tmp_path, transport, clock=lambda: 9.0)
    launched = runner.launch(_lane())
    (bot_state / "mode.json").write_text(
        json.dumps({"stop_error": {"text": f"Error: session {launched.agent_id} has already ended"}}), encoding="utf-8"
    )

    runner.stop(launched.agent_id)
    runner.stop(launched.agent_id)

    assert runner.stop_reply(launched.agent_id) == StopReply("already-ended", 9.0)
    assert runner.status(launched.agent_id) == "ended"
    assert len(_requests(transport, "stop")) == 1
    assert len([call for call in _calls(bot_state) if "-p" in call["argv"]]) == 1


@pytest.mark.parametrize(
    "lost_reply,error,expected",
    [(Exchanged(255, b"", "Connection closed"), RunnerOutage, "unknown"),
     (Exchanged(255, b"", "timed out after 255 seconds", timed_out=True), RunnerOutage, "unknown"),
     (Exchanged(255, b"\n", "profile: Permission denied\nConnection closed by remote host"), LaunchFailed, "unknown"),
     (Exchanged(0, b"truncated", ""), LaunchFailed, "no-reply")],
)
def test_remote_launch_replayed_after_a_lost_reply_returns_the_original_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_reply: Exchanged, error: type[Exception], expected: str,
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    dispatch_reply = transport.exchange
    lost: list[Exchanged] = []

    def _lose_the_first_launch_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        reply = dispatch_reply(argv, timeout=timeout, input=input)
        if json.loads(input)["op"] == "launch" and not lost:
            lost.append(reply)
            return lost_reply
        return reply

    monkeypatch.setattr(transport, "exchange", _lose_the_first_launch_reply)
    lane = _lane()

    with pytest.raises(error) as caught:
        _ssh_runner(tmp_path, transport, target=target).launch(lane)
    failure = claude_cloud.launch_failure_class(caught.value)
    assert submission_uncertain(caught.value) is (error is RunnerOutage)
    assert b"session_01TestClaude0001" in lost[0].stdout

    replayed = _ssh_runner(tmp_path, transport, target=target).launch(lane)

    assert replayed.adopted
    assert replayed.agent_id == "session_01TestClaude0001"
    assert len([call for call in _calls(bot_state) if "-p" not in call["argv"]]) == 1
    assert failure == expected
    assert LAUNCH_FAILURE_PHASE[failure] != "pre-invocation"
    sessions = sorted(path.name for path in (tmp_path / "work" / "sessions").glob("*.json"))
    assert sessions == ["session_01TestClaude0001.json"]
    for path in (tmp_path / "bot-work").rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            text = path.read_bytes()
            assert lane.brief.encode() not in text
            assert b"SECRET_SIG_TOKEN" not in text


@pytest.mark.parametrize(
    "stderr",
    ["ssh: connect to host bot.example port 22: Connection refused",
     "ssh: Could not resolve hostname bot.example: nodename nor servname provided, or not known",
     "kex_exchange_identification: Connection closed by remote host",
     "Unable to negotiate with 10.0.0.5 port 22: no matching host key type found. Their offer: ssh-dss",
     "Connection timed out during banner exchange"],
)
def test_remote_launch_that_never_reached_the_bot_is_a_definite_outage(tmp_path: Path, stderr: str) -> None:
    class _Unreachable(_CannedOpTransport):
        def exchange(self, argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
            self.calls.append((list(argv), input, timeout))
            return Exchanged(255, b"", stderr)

    transport = _Unreachable(CANNED_OK)
    with pytest.raises(RunnerOutage, match="cannot reach") as caught:
        _ssh_runner(tmp_path, transport).launch(_lane())
    assert not submission_uncertain(caught.value)
    assert [req["op"] for req in _requests(transport, "launch")] == ["launch"]


def test_remote_launch_replayed_under_a_new_account_stops_under_the_launch_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    original_account = tmp_path / "original-account"
    dispatch_reply = transport.exchange
    lost: list[Exchanged] = []

    def _lose_the_first_launch_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        reply = dispatch_reply(argv, timeout=timeout, input=input)
        if json.loads(input)["op"] == "launch" and not lost:
            lost.append(reply)
            return Exchanged(255, b"", "Connection closed")
        return reply

    monkeypatch.setattr(transport, "exchange", _lose_the_first_launch_reply)
    with pytest.raises(RunnerOutage):
        _ssh_runner(tmp_path, transport, target=target, config_dir=original_account).launch(_lane())
    (bot_state / "mode.json").write_text(json.dumps({"session_config_dir": str(original_account)}), encoding="utf-8")

    replayer = _ssh_runner(tmp_path, transport, target=target, config_dir=tmp_path / "new-account")
    launched = replayer.launch(_lane())
    replayer.stop(launched.agent_id)

    assert [req["config_dir"] for req in _requests(transport, "stop")] == [str(original_account)]
    assert replayer.status(launched.agent_id) == "ended"


def test_remote_launch_ok_false_payload_is_never_replayed_as_a_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, _bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    sid = "session_01TestClaude0001"
    failed = json.dumps({"ok": False, "error": "rate limit", "session_id": sid, "url": f"https://claude.ai/code/{sid}"})
    monkeypatch.setattr(
        _claude_cloud_exec,
        "_run_pty",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=failed, stderr=""),
    )

    with pytest.raises(UsageLimit):
        _ssh_runner(tmp_path, transport, target=target).launch(_lane())
    with pytest.raises(UsageLimit):
        _ssh_runner(tmp_path, transport, target=target).launch(_lane())

    assert len(_requests(transport, "launch")) == 2
    assert not list((tmp_path / "work" / "sessions").glob("*.json"))


def test_remote_stop_on_another_host_keeps_a_not_found_session_running(tmp_path: Path) -> None:
    old_transport, old_state = _bot_transport(tmp_path, "old")
    new_transport, new_state = _bot_transport(tmp_path, "new")
    (new_state / "mode.json").write_text(json.dumps({"session_config_dir": "/other/account"}), encoding="utf-8")
    config_dir = tmp_path / "shared" / ".claude-qa"
    old_host = BotSshTarget("pc", "old-host", "claude-bot", str(tmp_path / "old-work"))
    new_host = BotSshTarget("mac", "new-host", "claude-bot", str(tmp_path / "new-work"))
    launched = _ssh_runner(tmp_path, old_transport, target=old_host, config_dir=config_dir).launch(_lane())

    with pytest.raises(LaunchFailed, match="not found"):
        _ssh_runner(tmp_path, new_transport, target=new_host, config_dir=config_dir).stop(launched.agent_id)
    assert _ssh_runner(tmp_path, new_transport, target=new_host).status(launched.agent_id) == "running"
    assert _ssh_runner(tmp_path, new_transport, target=new_host).stop_reply(launched.agent_id).reply_class == "unknown"

    _ssh_runner(tmp_path, old_transport, target=old_host, config_dir=config_dir).stop(launched.agent_id)
    assert len([call for call in _calls(old_state) if "-p" in call["argv"]]) == 1
    assert _ssh_runner(tmp_path, old_transport, target=old_host).status(launched.agent_id) == "ended"


def test_local_stop_of_a_session_launched_over_ssh_keeps_not_found_retryable(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    (state_dir / "mode.json").write_text(json.dumps({"session_config_dir": "/other/account"}), encoding="utf-8")
    sessions = tmp_path / "work" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session_remote01.json").write_text(
        json.dumps(
            {
                "agent_id": "session_remote01",
                "checkout": BOT_CHECKOUT,
                "config_dir": str(tmp_path / "claude-qa-config"),
                "host": "claude-bot@pc-wsl-claude-bot",
                "state": "running",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(LaunchFailed, match="not found"):
        runner.stop("session_remote01")
    assert runner.status("session_remote01") == "running"
    assert runner.stop_reply("session_remote01").reply_class == "unknown"
    assert _session_record(tmp_path, "session_remote01")["state"] == "running"


SSH_VERSION = "2.1.400"
TEST_BOT = "qa-test-bot"


def _host_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeTransport:
    bin_dir = tmp_path / "bin"
    _write_fake_claude(bin_dir, tmp_path / "state")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    config_dir = tmp_path / "claude-config"
    config_dir.mkdir()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config_dir))
    transport = _FakeTransport(reply=_ok_reply(SSH_VERSION))
    monkeypatch.setattr(claude_cloud, "SshTransport", lambda: transport)
    return transport


def _bot_machines() -> MachinesConfig:
    device = Device(
        name="pc",
        slot_max=10,
        harnesses={"claude": TEST_BOT},
        tailscale_name="pc.example.ts.net",
        workdir_root="/home/{bot}/factory-work",
        ssh_alias="pc-wsl-{bot}",
    )
    return MachinesConfig(devices=(device,), orch_host="pc")


def _assert_one_ssh_version(transport: _FakeTransport) -> None:
    assert len(transport.calls) == 1
    argv, stdin, _timeout = transport.calls[0]
    assert argv[0] == "ssh"
    assert argv[argv.index("-l") + 1] == TEST_BOT
    assert argv[argv.index("--") + 1] == f"pc-wsl-{TEST_BOT}"
    assert json.loads(stdin)["op"] == "version"


def test_create_for_host_without_machines_pings_locally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _host_env(tmp_path, monkeypatch)

    assert qa_runners.create_for_host(RUNNER_NAME, None).ping() == "2.1.323"
    assert transport.calls == []


def test_create_for_host_builds_a_runner_without_a_host_factory_like_create(tmp_path: Path) -> None:
    runner = qa_runners.create_for_host("local-docker", _bot_machines())
    assert type(runner) is type(qa_runners.create("local-docker"))


def test_create_for_host_reaches_the_claude_bot_over_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _host_env(tmp_path, monkeypatch)

    assert qa_runners.create_for_host(RUNNER_NAME, _bot_machines()).ping() == SSH_VERSION
    _assert_one_ssh_version(transport)


def test_create_for_host_unknown_name_raises_like_create(tmp_path: Path) -> None:
    with pytest.raises(KeyError) as expected:
        qa_runners.create("nope")
    with pytest.raises(KeyError) as actual:
        qa_runners.create_for_host("nope", _bot_machines())
    assert actual.value.args == expected.value.args


def test_qa_smoke_pings_the_claude_bot_over_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _host_env(tmp_path, monkeypatch)
    config = _smoke_config(tmp_path)

    checks = {check.name: check for check in qa_smoke.run(config, "acme/widgets", RUNNER_NAME, _bot_machines())}

    assert all(check.ok for check in checks.values()), checks
    assert checks["runner"].detail == f"claude-cloud {SSH_VERSION}"
    _assert_one_ssh_version(transport)


def test_qa_smoke_with_a_local_orch_host_pings_locally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _host_env(tmp_path, monkeypatch)
    config = _smoke_config(tmp_path)

    checks = {check.name: check for check in qa_smoke.run(config, "acme/widgets", RUNNER_NAME, _local_machines(tmp_path))}

    assert all(check.ok for check in checks.values()), checks
    assert checks["runner"].detail == "claude-cloud 2.1.323"
    assert transport.calls == []


def test_cli_qa_smoke_builds_the_runner_from_machines_yml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = _host_env(tmp_path, monkeypatch)
    machines = _bot_machines()
    monkeypatch.setattr(qa_command, "_machines_config", lambda path, *, required: machines)
    argv = ["qa", "smoke", "--repo", "acme/widgets", "--runner", RUNNER_NAME, "--orch", str(_smoke_orch(tmp_path))]

    assert cli.main(argv) == 0, capsys.readouterr()
    assert f"ok runner: claude-cloud {SSH_VERSION}" in capsys.readouterr().out
    _assert_one_ssh_version(transport)


def test_cli_qa_smoke_reports_an_invalid_machines_yml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = _host_env(tmp_path, monkeypatch)

    def _invalid(path: object, *, required: bool) -> MachinesConfig:
        raise ValueError("machines.yml: bad\n  device")

    monkeypatch.setattr(qa_command, "_machines_config", _invalid)
    argv = ["qa", "smoke", "--repo", "acme/widgets", "--runner", RUNNER_NAME, "--orch", str(_smoke_orch(tmp_path))]

    assert cli.main(argv) == 1
    assert capsys.readouterr().err.splitlines() == ["orch qa smoke: machines.yml: bad device"]
    assert transport.calls == []


SESSION_NOT_FOUND_ON_BOT = {
    "stop": {"ok": False, "kind": "cli_error", "returncode": 1, "stderr": "Error: session session_01TestClaude0001 not found"}
}


def test_ssh_runner_stops_a_locally_launched_session_under_its_launch_account(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane())
    (state_dir / "mode.json").write_text(
        json.dumps({"session_config_dir": str(tmp_path / "claude-qa-config")}), encoding="utf-8"
    )
    transport = _CannedOpTransport(SESSION_NOT_FOUND_ON_BOT)
    upgraded = ClaudeCloudRunner(
        replace(runner.config, config_dir=Path("/srv/test/bot-account")),
        home=tmp_path / "home",
        environ=runner._environ,
        remote=lambda: _bot_target(tmp_path),
        transport=transport,
    )

    upgraded.stop(launched.agent_id)

    assert _stop_accounts(state_dir) == [str(tmp_path / "claude-qa-config")]
    assert _requests(transport, "stop") == []
    assert upgraded.status(launched.agent_id) == "ended"


@pytest.mark.parametrize("machines", [None, _bot_machines()], ids=["local", "ssh"])
def test_worker_restarted_into_ssh_mode_times_out_a_locally_launched_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machines: MachinesConfig | None
) -> None:
    source, _ = _source_repo(tmp_path)
    _write_fake_claude(tmp_path / "bin", tmp_path / "cli-state")
    for name, value in {
        CONFIG_DIR_ENV: tmp_path / "worker-account",
        WORK_ROOT_ENV: tmp_path / "work",
        REPO_CACHE_ENV: tmp_path / "cache",
        REPO_URL_TEMPLATE_ENV: source,
        BINARY_ENV: tmp_path / "bin" / "claude",
        ENVIRONMENTS_ENV: json.dumps({"full-stack": "ccpool_fake"}),
    }.items():
        monkeypatch.setenv(name, str(value))
    transport = _CannedOpTransport(SESSION_NOT_FOUND_ON_BOT)
    monkeypatch.setattr(claude_cloud, "SshTransport", lambda: transport)
    lab = Lab(tmp_path / "lab", lanes=1)
    lab.fakes[RUNNER_NAME] = _runner_ignoring_synthetic_commits(qa_runners.create(RUNNER_NAME))
    lab.worker = lab.new_worker()
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick(2)
    assert lab.run.rows("SELECT agent_id FROM qa_lanes") == [("session_01TestClaude0001",)]

    monkeypatch.setenv(CONFIG_DIR_ENV, "/srv/test/bot-account")
    lab.fakes[RUNNER_NAME] = qa_runners.create_for_host(RUNNER_NAME, machines)
    lab.worker = lab.new_worker()
    lab.tick(20)

    assert [lane[3] for lane in lab.lanes()] == ["timed-out"]
    assert _requests(transport, "stop") == []


@contextlib.contextmanager
def _sealed_accounts(tmp_path: Path, *names: str) -> Iterator[list[Path]]:
    dirs = []
    for name in names:
        config_dir = tmp_path / f"claude-{name}"
        config_dir.mkdir()
        (config_dir / ".credentials.json").write_text('{"token":"sk-ant-do-not-read-me"}\n', encoding="utf-8")
        (config_dir / ".credentials.json").chmod(0o000)
        dirs.append(config_dir)
    try:
        yield dirs
    finally:
        for config_dir in dirs:
            (config_dir / ".credentials.json").chmod(0o600)


def _pool(**targets: Path | str) -> dict[str, tuple[AccountTarget[str], ...]]:
    return {"qa-pool": tuple(AccountTarget(name.replace("_", "-"), str(target)) for name, target in targets.items())}


def _states(**by_name: AccountState) -> AccountStateReader:
    states = {name.replace("_", "-"): state for name, state in by_name.items()}
    return lambda accounts: {account: states[account] for account in accounts if account in states}


def _recording_run(log: list[tuple[list[str], Mapping[str, str] | None]]) -> RunCommand:
    def run(
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int = claude_cloud.DEFAULT_STOP_TIMEOUT_SECONDS,
    ) -> subprocess.CompletedProcess[str]:
        log.append((list(argv), env))
        return _default_run(argv, cwd=cwd, env=env, timeout=timeout)

    return run


def _checkouts_prepared(log: list[tuple[list[str], Mapping[str, str] | None]]) -> int:
    return sum(1 for argv, _env in log if argv[:2] == ["git", "checkout"])


def _launch_accounts(state_dir: Path) -> list[str | None]:
    return [call["claude_config_dir"] for call in _calls(state_dir) if "-p" not in call["argv"]]


def _marker_config_dir(runner: ClaudeCloudRunner, lane: Lane, launched: Launched) -> tuple[str, str]:
    lane_record = json.loads(runner._lane_marker(lane.lane_id).read_text(encoding="utf-8"))
    session_record = json.loads(runner._session_marker(launched.agent_id).read_text(encoding="utf-8"))
    return lane_record["config_dir"], session_record["config_dir"]


def test_config_from_env_reads_account_lists_and_refuses_malformed_json() -> None:
    cfg = ClaudeCloudConfig.from_env(
        {
            ENVIRONMENTS_ENV: json.dumps(
                {
                    "qa-pool": [
                        {"account": "acct-a", "target": "/srv/claude-a"},
                        {"account": "acct-b", "target": "ccpool_b"},
                    ],
                    "qa-legacy": "/srv/claude-legacy",
                }
            )
        }
    )
    assert dict(cfg.environments) == {
        "qa-pool": (AccountTarget("acct-a", "/srv/claude-a"), AccountTarget("acct-b", "ccpool_b")),
        "qa-legacy": "/srv/claude-legacy",
    }
    assert dict(ClaudeCloudConfig.from_env({}).environments) == {}
    with pytest.raises(LaunchFailed):
        ClaudeCloudConfig.from_env({ENVIRONMENTS_ENV: '{"qa-pool": '})


@pytest.mark.parametrize("kind", ["config-dir", "ccpool"])
def test_one_entry_account_list_launches_like_the_single_account_path(tmp_path: Path, kind: str) -> None:
    source, _ = _source_repo(tmp_path)
    with _sealed_accounts(tmp_path, "a") as (account_dir,):
        target = str(account_dir) if kind == "config-dir" else "ccpool_qa_a"
        scalar, state_dir = _runner(tmp_path, source=source, environments={"qa-pool": target})
        listed, _ = _runner(tmp_path, source=source, bin_dir=tmp_path / "bin", environments=_pool(acct_a=target))
        scalar_lane = _lane("lane-scalar", environment="qa-pool")
        listed_lane = _lane("lane-listed", environment="qa-pool")

        scalar_launch = scalar.launch(scalar_lane)
        listed_launch = listed.launch(listed_lane)

        scalar_call, listed_call = _calls(state_dir)
        assert listed_call["argv"] == scalar_call["argv"]
        assert listed_call["claude_config_dir"] == scalar_call["claude_config_dir"]
        assert listed_call["cwd"] == scalar_call["cwd"]
        assert _marker_config_dir(listed, listed_lane, listed_launch) == _marker_config_dir(
            scalar, scalar_lane, scalar_launch
        )


def test_pooled_launch_picks_the_account_with_the_most_headroom(tmp_path: Path) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _runner(
            tmp_path,
            environments=_pool(acct_a=account_a, acct_b=account_b),
            account_states=_states(acct_a=AccountState(score=0.2), acct_b=AccountState(score=0.9)),
        )
        lane = _lane(environment="qa-pool")

        launched = runner.launch(lane)

        assert _launch_accounts(state_dir) == [str(account_b)]
        assert "--environment" not in _calls(state_dir)[0]["argv"]
        assert _marker_config_dir(runner, lane, launched) == (str(account_b), str(account_b))


@pytest.mark.parametrize(
    "unavailable", [AccountState(score=1.0, paused=True), AccountState(score=1.0, signed_in=False)]
)
def test_pooled_launch_skips_a_paused_or_signed_out_account(tmp_path: Path, unavailable: AccountState) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _runner(
            tmp_path,
            environments=_pool(acct_a=account_a, acct_b=account_b),
            account_states=_states(acct_a=unavailable, acct_b=AccountState(score=0.1)),
        )

        runner.launch(_lane(environment="qa-pool"))

        assert _launch_accounts(state_dir) == [str(account_b)]


def test_pooled_launch_retries_the_next_account_on_usage_limit_and_stops_under_it(tmp_path: Path) -> None:
    log: list[tuple[list[str], Mapping[str, str] | None]] = []
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _runner(
            tmp_path,
            environments=_pool(acct_a=account_a, acct_b=account_b),
            account_states=_states(acct_a=AccountState(score=0.9), acct_b=AccountState(score=0.1)),
            run=_recording_run(log),
        )
        (state_dir / "mode.json").write_text(
            json.dumps({"limited_config_dirs": [str(account_a)], "session_config_dir": str(account_b)}),
            encoding="utf-8",
        )
        lane = _lane(environment="qa-pool")

        launched = runner.launch(lane)

        assert _launch_accounts(state_dir) == [str(account_a), str(account_b)]
        assert _checkouts_prepared(log) == 1
        assert _marker_config_dir(runner, lane, launched) == (str(account_b), str(account_b))

        runner.stop(launched.agent_id)
        assert _stop_accounts(state_dir) == [str(account_b)]
        assert runner.status(launched.agent_id) == "ended"


def test_pooled_launch_raises_usage_limit_after_one_attempt_per_account(tmp_path: Path) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _runner(tmp_path, environments=_pool(acct_a=account_a, acct_b=account_b))
        (state_dir / "mode.json").write_text(
            json.dumps({"limited_config_dirs": [str(account_a), str(account_b)]}), encoding="utf-8"
        )
        lane = _lane(environment="qa-pool")

        with pytest.raises(UsageLimit):
            runner.launch(lane)

        assert _launch_accounts(state_dir) == [str(account_a), str(account_b)]
        assert not runner._lane_marker(lane.lane_id).exists()


def test_pooled_launch_with_no_eligible_account_fails_without_preparing_a_checkout(tmp_path: Path) -> None:
    log: list[tuple[list[str], Mapping[str, str] | None]] = []
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _runner(
            tmp_path,
            environments=_pool(acct_a=account_a, acct_b=account_b),
            account_states=_states(acct_a=AccountState(paused=True), acct_b=AccountState(signed_in=False)),
            run=_recording_run(log),
        )

        with pytest.raises(LaunchFailed):
            runner.launch(_lane(environment="qa-pool"))

        assert _calls(state_dir) == []
        assert log == []
        assert not runner.checkout_path_for("acme/widgets", "main").exists()


def test_pooled_ping_without_config_dir_env_uses_the_first_mapped_config_dir(tmp_path: Path) -> None:
    log: list[tuple[list[str], Mapping[str, str] | None]] = []
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, _ = _runner(
            tmp_path,
            environments={
                "qa-ccpool": "ccpool_qa_prod_01",
                **_pool(acct_p="ccpool_qa_pool", acct_a=account_a, acct_b=account_b),
            },
            run=_recording_run(log),
        )
        runner.config = replace(runner.config, config_dir=None)

        assert runner.ping() == "2.1.323"

        [(argv, env)] = log
        assert argv == ["claude", "--version"]
        assert env is not None and env["CLAUDE_CONFIG_DIR"] == str(account_a)


def test_remote_pooled_launch_retries_the_next_account_on_usage_limit(tmp_path: Path) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    account_a, account_b = tmp_path / "bot-claude-a", tmp_path / "bot-claude-b"
    runner = _ssh_runner(tmp_path, transport, target=target, environments=_pool(acct_a=account_a, acct_b=account_b))
    (bot_state / "mode.json").write_text(json.dumps({"limited_config_dirs": [str(account_a)]}), encoding="utf-8")
    lane = _lane(environment="qa-pool")

    with mock.patch.object(_claude_cloud_exec, "_prepare_checkout", wraps=_claude_cloud_exec._prepare_checkout) as prep:
        launched = runner.launch(lane)

    assert prep.call_count == 1
    assert len(_requests(transport, "launch")) == 1
    assert _launch_accounts(bot_state) == [str(account_a), str(account_b)]
    assert _marker_config_dir(runner, lane, launched) == (str(account_b), str(account_b))
    session = json.loads(runner._session_marker(launched.agent_id).read_text(encoding="utf-8"))
    assert session["host"] == target.label


def test_remote_pooled_launch_fails_with_usage_limit_once_every_account_is_limited(tmp_path: Path) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    account_a, account_b = tmp_path / "bot-claude-a", tmp_path / "bot-claude-b"
    runner = _ssh_runner(tmp_path, transport, environments=_pool(acct_a=account_a, acct_b=account_b))
    (bot_state / "mode.json").write_text(
        json.dumps({"limited_config_dirs": [str(account_a), str(account_b)]}), encoding="utf-8"
    )
    lane = _lane(environment="qa-pool")

    with pytest.raises(UsageLimit):
        runner.launch(lane)

    assert len(_requests(transport, "launch")) == 1
    assert _launch_accounts(bot_state) == [str(account_a), str(account_b)]
    assert not runner._lane_marker(lane.lane_id).exists()


def test_remote_pooled_launch_with_no_eligible_account_and_no_receipt_fails_without_launching(
    tmp_path: Path,
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    runner = _ssh_runner(
        tmp_path, transport, environments=_pool(acct_a=tmp_path / "bot-claude-a", acct_b=tmp_path / "bot-claude-b")
    )
    runner._account_states = _states(acct_a=AccountState(paused=True), acct_b=AccountState(limited=True))

    with pytest.raises(UsageLimit):
        runner.launch(_lane(environment="qa-pool"))

    assert [request["accounts"] for request in _requests(transport, "launch")] == [[]]
    assert _launch_accounts(bot_state) == []
    assert not (tmp_path / "bot-work" / "checkouts").exists()


def test_remote_pooled_launch_replayed_while_every_account_is_paused_adopts_the_original_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    account_a, account_b = tmp_path / "bot-claude-a", tmp_path / "bot-claude-b"
    dispatch_reply = transport.exchange
    lost: list[Exchanged] = []

    def _lose_the_first_launch_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        reply = dispatch_reply(argv, timeout=timeout, input=input)
        if json.loads(input)["op"] == "launch" and not lost:
            lost.append(reply)
            return Exchanged(255, b"", "Connection closed")
        return reply

    monkeypatch.setattr(transport, "exchange", _lose_the_first_launch_reply)
    lane = _lane(environment="qa-pool")
    pool = _pool(a=account_a, b=account_b)

    with pytest.raises(RunnerOutage):
        _ssh_runner(tmp_path, transport, target=target, environments=pool).launch(lane)
    assert b"session_01TestClaude0001" in lost[0].stdout

    replay = _ssh_runner(tmp_path, transport, target=target, environments=pool)
    replay._account_states = lambda ids: {i: AccountState(paused=True) for i in ids}
    replayed = replay.launch(lane)

    assert replayed.agent_id == "session_01TestClaude0001"
    assert _launch_accounts(bot_state) == [str(account_a)]
    assert _marker_config_dir(replay, lane, replayed) == (str(account_a), str(account_a))


def test_create_hands_the_account_state_reader_to_the_claude_cloud_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, ...]] = []

    def reader(accounts: Sequence[str]) -> Mapping[str, AccountState]:
        seen.append(tuple(accounts))
        return {account: AccountState(paused=True) for account in accounts}

    monkeypatch.setenv(WORK_ROOT_ENV, str(tmp_path / "work"))
    monkeypatch.setenv(
        ENVIRONMENTS_ENV,
        json.dumps({"qa-pool": [{"account": "acct-a", "target": "/srv/a"}, {"account": "acct-b", "target": "/srv/b"}]}),
    )
    runner = qa_runners.create(RUNNER_NAME, account_states=reader)

    with pytest.raises(LaunchFailed, match="signed in"):
        runner.launch(_lane(environment="qa-pool"))
    assert seen == [("acct-a", "acct-b")]


def _db_world(tmp_path: Path, *, paused: frozenset[str] = frozenset()) -> tuple[SQLiteJobQueue, MachinesConfig]:
    (tmp_path / "state").mkdir()
    queue = SQLiteJobQueue(tmp_path / "state" / "orch.db", clock=lambda: 1_800_000_000.0)
    usage_readings.migrate(queue.path, queue.connect, directory=tmp_path / "backups")
    return queue, _db_machines(tmp_path, paused=paused)


def _db_machines(tmp_path: Path, *, paused: frozenset[str] = frozenset()) -> MachinesConfig:
    accounts = tuple(
        Account(name, "claude", signed_in_on=frozenset({"here"}), paused=name in paused) for name in ("acct-a", "acct-b")
    )
    return replace(_local_machines(tmp_path), accounts=accounts)


def _headroom(queue: SQLiteJobQueue, **left: float) -> None:
    now = queue.now()
    with queue.connect() as connection:
        for name, headroom in left.items():
            reading = usage_readings.Reading("five_hour", round(1 - headroom, 6), int(now) + 3600, now)
            usage_readings.store(
                connection, harness="claude", bot="claude-bot", device="here", job_id="seed",
                readings=[reading], account=name.replace("_", "-"), own_login=False,
            )


def _limit(queue: SQLiteJobQueue, account: str) -> None:
    job = queue.enqueue(
        JobRequest(repo="acme/widgets", ticket_id="9", action="build", recipient="claude",
                   source_comment_id=f"go-{account}", timeout_seconds=3600),
        dedupe_key=f"build:9:{account}",
    ).id
    now = queue.now()
    with queue.connect() as connection:
        assert lane_limit.record(connection, job_id=job, harness="claude", bot="claude-bot", account=account,
                                 limit=lane_limit.UsageLimit(int(now) + 3600), now=now) is not None


def _db_launch(tmp_path: Path, queue: SQLiteJobQueue, machines: MachinesConfig) -> str:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _runner(
            tmp_path,
            environments=_pool(acct_a=account_a, acct_b=account_b),
            account_states=db_account_reader(queue, lambda: machines),
        )
        runner.launch(_lane(environment="qa-pool"))
        (config_dir,) = _launch_accounts(state_dir)
    return {str(account_a): "acct-a", str(account_b): "acct-b"}[config_dir]


@pytest.mark.parametrize(("left", "picked"), [((0.2, 0.9), "acct-b"), ((0.9, 0.2), "acct-a")])
def test_db_reader_launches_under_the_account_with_the_most_headroom(
    tmp_path: Path, left: tuple[float, float], picked: str
) -> None:
    queue, machines = _db_world(tmp_path)
    _headroom(queue, acct_a=left[0], acct_b=left[1])

    assert _db_launch(tmp_path, queue, machines) == picked


def test_db_reader_skips_an_account_paused_in_machines_config(tmp_path: Path) -> None:
    queue, machines = _db_world(tmp_path, paused=frozenset({"acct-a"}))
    _headroom(queue, acct_a=0.9, acct_b=0.2)

    assert _db_launch(tmp_path, queue, machines) == "acct-b"


def _hold(connection: sqlite3.Connection, machines: MachinesConfig, now: float) -> None:
    account_doctor.hold(connection, "acct-a", "here", "runtime", "signed out", now)


def _not_ok(connection: sqlite3.Connection, machines: MachinesConfig, now: float) -> None:
    rows = [
        account_doctor.SignIn(account, "here", status, None, None, None, now, "")
        for account, status in (("acct-a", "mismatch"), ("acct-b", "ok"))
    ]
    account_doctor.write(connection, rows, machines, None, now)


@pytest.mark.parametrize("sign_out", [_hold, _not_ok], ids=["signin-hold", "signin-not-ok"])
def test_db_reader_skips_an_account_not_signed_in_on_the_orch_host(
    tmp_path: Path, sign_out: Callable[[sqlite3.Connection, MachinesConfig, float], None]
) -> None:
    queue, machines = _db_world(tmp_path)
    _headroom(queue, acct_a=0.9, acct_b=0.2)
    with queue.connect() as connection:
        sign_out(connection, machines, queue.now())

    assert _db_launch(tmp_path, queue, machines) == "acct-b"


def test_db_reader_skips_an_account_with_an_active_lane_limit(tmp_path: Path) -> None:
    queue, machines = _db_world(tmp_path)
    _headroom(queue, acct_a=0.9, acct_b=0.2)
    _limit(queue, "acct-a")

    assert _db_launch(tmp_path, queue, machines) == "acct-b"


@pytest.mark.parametrize(
    ("pooled", "limited", "yields"),
    [(True, ("acct-a",), False), (True, ("acct-a", "acct-b"), True), (False, ("acct-a",), True)],
    ids=["one-pooled-limited", "every-pooled-limited", "unpooled"],
)
def test_a_limit_on_one_pooled_account_leaves_qa_claiming(
    tmp_path: Path, pooled: bool, limited: tuple[str, ...], yields: bool
) -> None:
    environments = {"full-stack": _pool(acct_a="/srv/a", acct_b="/srv/b")["qa-pool"] if pooled else "/srv/a"}
    runners = {RUNNER_NAME: ClaudeCloudRunner(ClaudeCloudConfig(None, environments=environments))}
    lab = Lab(tmp_path, lanes=1, shares_usage_with=SHARED)
    lab.worker.serving = serving_accounts_for(runners)
    job = lab.enqueue(ids=2)
    for account in limited:
        _limit(lab.run.queue, account)

    lab.tick()

    assert len(lab.fakes[RUNNER_NAME].launched) == (0 if yields else 1)
    yielded = lab.run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-yielded'", job)
    assert yielded == ([("qa-yielded",)] if yields else [])


def test_read_account_states_without_machines_reads_only_the_database(tmp_path: Path) -> None:
    queue, _ = _db_world(tmp_path)
    _headroom(queue, acct_a=0.3)
    _limit(queue, "acct-b")
    with _sealed_accounts(tmp_path, "a", "b") as sealed, queue.connect() as connection:
        states = read_account_states(connection, None, ["acct-a", "acct-b"], queue.now())
        for config_dir in sealed:
            with pytest.raises(PermissionError):
                (config_dir / ".credentials.json").read_text()

    assert states == {
        "acct-a": AccountState(score=7.2),
        "acct-b": AccountState(score=UNREAD_RATE, limited=True),
    }


def _plan_order(reader: AccountStateReader, *accounts: str) -> list[str]:
    pool = AccountPool([AccountTarget(name, name) for name in accounts], reader)
    return [target.account for target in pool.plan().order]


def test_undeclared_accounts_skipped_when_machines_present(tmp_path: Path) -> None:
    queue, machines = _db_world(tmp_path)
    assert _plan_order(db_account_reader(queue, lambda: machines), "unknown-a", "unknown-b", "claude-default") == [
        "claude-default"
    ]
    assert _plan_order(db_account_reader(queue, lambda: None), "unknown-a", "unknown-b") == ["unknown-a", "unknown-b"]


def test_db_reader_without_machines_skips_a_held_or_signing_out_account(tmp_path: Path) -> None:
    queue, _ = _db_world(tmp_path)
    now = queue.now()
    with queue.connect() as connection:
        account_doctor.hold(connection, "held", orch_host(None), "runtime", "signed out", now)
        assert account_doctor.reserve_pair(connection, "logging-out", orch_host(None), "test", now)
        connection.commit()

    assert _plan_order(db_account_reader(queue, lambda: None), "held", "logging-out", "ready") == ["ready"]


_LIVE_MACHINES = """\
orch_host: box
devices:
  - name: box
    local: true
    slot_max: 2
    home: /home/{bot}
    harnesses: {claude: claude-bot}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
accounts:
  - id: onboarded
    harness: claude
    signed_in_on: [pc]
"""


def test_db_reader_follows_adopted_machines_settings_without_a_restart(tmp_path: Path) -> None:
    queue, _ = _db_world(tmp_path)
    path = tmp_path / "live" / "machines.yml"
    path.parent.mkdir()
    path.write_text(_LIVE_MACHINES, encoding="utf-8")
    initial, findings = load_machines_yml(path)
    assert initial is not None, findings
    reader = db_account_reader(queue, latest_machines(path, initial))
    reader(["onboarded"])
    path.write_text(
        _LIVE_MACHINES.replace("signed_in_on: [pc]", "signed_in_on: [pc, box]")
        + "  - id: newly-paused\n    harness: claude\n    signed_in_on: [box]\n    paused: true\n",
        encoding="utf-8",
    )
    now = queue.now()
    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        _, adopted = live_settings.adopted(connection, path)
        connection.commit()
        rows = [
            account_doctor.SignIn(name, "box", "ok", None, None, None, now, "")
            for name in ("onboarded", "newly-paused")
        ]
        account_doctor.write(connection, rows, adopted, None, now)

    assert _plan_order(reader, "newly-paused", "onboarded", "claude-default") == ["onboarded", "claude-default"]


def test_db_reader_keeps_an_adopted_pause_after_the_account_leaves_machines_yml(tmp_path: Path) -> None:
    queue, _ = _db_world(tmp_path)
    path = tmp_path / "live" / "machines.yml"
    path.parent.mkdir()
    path.write_text(_LIVE_MACHINES.replace("signed_in_on: [pc]", "signed_in_on: [box]\n    paused: true"), encoding="utf-8")
    initial, findings = load_machines_yml(path)
    assert initial is not None, findings
    now = queue.now()
    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        _, adopted = live_settings.adopted(connection, path)
        connection.commit()
        account_doctor.write(
            connection, [account_doctor.SignIn("onboarded", "box", "ok", None, None, None, now, "")], adopted, None, now
        )
    reader = db_account_reader(queue, latest_machines(path, initial))
    assert _plan_order(reader, "onboarded") == []

    path.write_text(_LIVE_MACHINES.split("accounts:")[0], encoding="utf-8")
    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        live = live_settings.requested(connection, path)
        connection.commit()
    assert live.accounts["onboarded"].paused and live.adopted_accounts["onboarded"].paused

    assert _plan_order(reader, "onboarded") == []

    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        live, _ = live_settings.adopted(connection, path)
        connection.commit()
    assert "onboarded" not in live.accounts

    assert _plan_order(reader, "onboarded", "claude-default") == ["claude-default"]
    restarted, findings = load_machines_yml(path)
    assert restarted is not None, findings
    assert _plan_order(db_account_reader(queue, lambda: restarted), "onboarded") == []


OTHER_REPO = "acme/other"


def _pooled_lab(
    tmp_path: Path, environments: EnvironmentMap, machines: MachinesConfig | None = None
) -> tuple[Lab, Path]:
    lab = Lab(tmp_path / "lab", lanes=1, shares_usage_with=SHARED)
    runner, state_dir = _runner(
        tmp_path, environments=environments, account_states=db_account_reader(lab.run.queue, lambda: machines)
    )
    lab.fakes[RUNNER_NAME] = _runner_ignoring_synthetic_commits(runner)
    lab.worker = lab.new_worker()
    lab.worker.serving = serving_accounts_for({RUNNER_NAME: runner})
    base = lab.run.thread.base.factory
    assert base.qa is not None
    other = replace(base, qa=replace(base.qa, runners=(QaRunner(RUNNER_NAME, "other-env"),)))
    lab.worker.factory = lambda repo: other if repo == OTHER_REPO else base
    lab.worker.evidence = {**lab.evidence, OTHER_REPO: lab.evidence[REPO.lower()]}
    return lab, state_dir


def _job_state(lab: Lab, job: str) -> str:
    [(state,)] = lab.run.rows("SELECT state FROM jobs WHERE id = ?", job)
    return state


def _yields(lab: Lab, job: str) -> list[str]:
    return [detail for (detail,) in lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-yielded'", job
    )]


def test_a_limit_under_a_scalar_environment_pauses_qa_recipient_wide(tmp_path: Path) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        lab, state_dir = _pooled_lab(
            tmp_path, {"full-stack": str(account_a), "other-env": (AccountTarget("acct-b", str(account_b)),)}
        )
        job = lab.enqueue(ids=1)
        _limit(lab.run.queue, "acct-a")

        lab.tick()

    assert _job_state(lab, job) == "queued"
    assert len(_yields(lab, job)) == 1
    assert _launch_accounts(state_dir) == []


def test_a_limited_pool_yields_without_holding_back_another_environments_pool(tmp_path: Path) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        lab, state_dir = _pooled_lab(tmp_path, {
            "full-stack": (AccountTarget("acct-a", str(account_a)),),
            "other-env": (AccountTarget("acct-b", str(account_b)),),
        })
        limited = lab.enqueue(ids=1)
        _limit(lab.run.queue, "acct-a")

        lab.tick()
        free = lab.enqueue(ids=1, ticket="785", repo=OTHER_REPO)
        lab.tick()

    assert _job_state(lab, limited) == "queued"
    assert len(_yields(lab, limited)) == 1
    assert lab.run.rows("SELECT runner FROM qa_runner_backoff") == []
    assert _launch_accounts(state_dir) == [str(account_b)]


def test_qa_requeued_for_usage_yields_to_a_queued_build_while_one_serving_account_is_free(tmp_path: Path) -> None:
    machines = _db_machines(tmp_path)
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        lab, state_dir = _pooled_lab(tmp_path, {"full-stack": (
            AccountTarget("acct-a", str(account_a)), AccountTarget("acct-b", str(account_b)),
        )}, machines)
        lab.worker.recipient_serving = recipient_serving(lambda: machines)
        (state_dir / "mode.json").write_text(
            json.dumps({"limited_config_dirs": [str(account_a), str(account_b)]}), encoding="utf-8"
        )
        job = lab.enqueue(ids=1)
        lab.tick()
        assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
            ("claude-cloud:UsageLimit",)
        ]
        (state_dir / "mode.json").unlink()
        _limit(lab.run.queue, "acct-a")
        lab.run.now[0] += 301

        lab.tick()

    assert _job_state(lab, job) == "queued"
    assert _yields(lab, job) == ["behind queued claude jobs"]
    assert len(_launch_accounts(state_dir)) == 2


def test_only_config_dir_targets_switch_the_login_between_pooled_accounts(tmp_path: Path) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        (tmp_path / "shared").mkdir()
        (tmp_path / "distinct").mkdir()
        shared, shared_state = _runner(
            tmp_path / "shared", environments=_pool(first="ccpool_first", second="ccpool_second")
        )
        (shared_state / "mode.json").write_text(
            json.dumps({"limited_config_dirs": [str(shared.config.config_dir)]}), encoding="utf-8"
        )
        with pytest.raises(UsageLimit):
            shared.launch(_lane("lane-shared", environment="qa-pool"))
        assert _launch_accounts(shared_state) == [str(shared.config.config_dir)] * 2

        distinct, distinct_state = _runner(tmp_path / "distinct", environments=_pool(first=account_a, second=account_b))
        (distinct_state / "mode.json").write_text(
            json.dumps({"limited_config_dirs": [str(account_a)]}), encoding="utf-8"
        )
        distinct.launch(_lane("lane-distinct", environment="qa-pool"))
        assert _launch_accounts(distinct_state) == [str(account_a), str(account_b)]


def test_remote_exec_detects_packed_trust_prompt_and_fails_fast(tmp_path: Path) -> None:
    assert _claude_cloud_exec._looks_like_trust_prompt(PACKED_TRUST_PROMPT)
    assert not _claude_cloud_exec._looks_like_trust_prompt(MEASURED_780_TRANSCRIPT)
    assert not _claude_cloud_exec._looks_like_trust_prompt('{"ok": true, "title": "Quick safety check trust this folder"}')
    transport, bot_state = _bot_transport(tmp_path)
    (bot_state / "mode.json").write_text(json.dumps({"trust_prompt": "packed"}), encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(LaunchFailed, match="workspace trust is not accepted"):
        _ssh_runner(tmp_path, transport).launch(_lane("lane-packed-remote"))
    assert time.monotonic() - started < 10


def test_remote_exec_detects_trust_prompt_when_markers_and_ansi_split_across_reads(tmp_path: Path) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    (bot_state / "mode.json").write_text(json.dumps({"trust_prompt": "split"}), encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(LaunchFailed, match="workspace trust is not accepted") as caught:
        _ssh_runner(tmp_path, transport).launch(_lane("lane-split-remote"))
    assert claude_cloud.launch_failure_class(caught.value) == "workspace-refused"
    assert time.monotonic() - started < 10


def test_remote_timeout_includes_sanitized_pty_output_without_leaking_links() -> None:
    reply = _reply(
        "timeout",
        error="claude --cloud launch timed out",
        output="Waiting on prompt https://storage.googleapis.com/bucket?X-Amz-Signature=TOPSECRET sk-ant-secret123",
    )
    helper = _RemoteHelper(BOT_TARGET, _FakeTransport(reply=reply))

    with pytest.raises(RunnerOutage) as exc_info:
        helper.run(
            _claude_cloud_exec.VersionRequest(claude_binary="claude", config_dir=None, timeout=5.0),
            timeout=10.0,
        )
    message = str(exc_info.value)
    assert "output: Waiting on prompt <url> <redacted>" in message
    assert "TOPSECRET" not in message
    assert "sk-ant-secret123" not in message


# Fake values only. Each leaked fragment must be absent from the shared redactor's output.
_SECRET_PATTERNS = (
    ("Authorization: Basic dXNlcjpmYWtlLXBhc3N3b3Jk", "dXNlcjpmYWtlLXBhc3N3b3Jk"),
    ("Cookie: session=fake-cookie-value", "fake-cookie-value"),
    ("Set-Cookie: session=fake-set-cookie-value; HttpOnly", "fake-set-cookie-value"),
    ("login failed password=fake-password-value", "fake-password-value"),
    ('{"api_key": "fake-api-key-value"}', "fake-api-key-value"),
    ('{"token": "fake-json-token-value"}', "fake-json-token-value"),
    ('{"secret": "fake-json-secret-value"}', "fake-json-secret-value"),
    (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIFakePrivateKeyOnlyForTests\n-----END RSA PRIVATE KEY-----",
        "MIIFakePrivateKeyOnlyForTests",
    ),
    ("auth ghp_FakeGitHubPatValueForTests", "ghp_FakeGitHubPatValueForTests"),
    ("auth gho_FakeGitHubOauthValueForTests", "gho_FakeGitHubOauthValueForTests"),
    ("auth github_pat_FakeFineGrainedValue12", "github_pat_FakeFineGrainedValue12"),
    ("clone ssh://user:fake-ssh-pass@host.example/repo.git", "fake-ssh-pass"),
    ("fetch ftp://user:fake-ftp-pass@host.example/file", "fake-ftp-pass"),
)


@pytest.mark.parametrize("raw, leaked", _SECRET_PATTERNS)
def test_shared_sanitize_error_text_redacts_each_secret_pattern(raw: str, leaked: str) -> None:
    assert leaked not in _claude_cloud_exec._sanitize_error_text(raw)
    assert leaked not in claude_cloud._sanitize_error_text(raw)


def test_remote_timeout_redacts_authorization_and_credential_urls() -> None:
    reply = _reply(
        "timeout",
        error="claude --cloud launch timed out",
        output="Authorization: Basic dXNlcjpmYWtlLXBhc3N3b3Jk ssh://user:fake-ssh-pass@host.example/repo.git",
    )
    helper = _RemoteHelper(BOT_TARGET, _FakeTransport(reply=reply))

    with pytest.raises(RunnerOutage) as exc_info:
        helper.run(
            _claude_cloud_exec.VersionRequest(claude_binary="claude", config_dir=None, timeout=5.0),
            timeout=10.0,
        )
    message = str(exc_info.value)
    assert "dXNlcjpmYWtlLXBhc3N3b3Jk" not in message
    assert "fake-ssh-pass" not in message
    assert "output:" in message


def test_local_timeout_includes_sanitized_pty_output(tmp_path: Path) -> None:
    def fake_run_pty(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            argv,
            1,
            output=(
                "Authorization: Basic dXNlcjpmYWtlLXBhc3N3b3Jk "
                "ssh://user:fake-ssh-pass@host.example/repo.git "
                "password=fake-password-value"
            ),
        )

    runner, _ = _runner(tmp_path, launch_timeout=15, run_pty=fake_run_pty)
    with pytest.raises(RunnerOutage) as exc_info:
        runner.launch(_lane())
    message = str(exc_info.value)
    assert "dXNlcjpmYWtlLXBhc3N3b3Jk" not in message
    assert "fake-ssh-pass" not in message
    assert "fake-password-value" not in message
    assert "output:" in message


STALLED_DIAGNOSTIC = (
    "Fetching ssh://git@git.example.test/acme/widgets.git and git@git.example.test:acme/widgets.git\n"
    "x-api-key: dummy-api-key-0000\n"
    "Authorization: Basic ZHVtbXk6ZHVtbXk=\n"
)
STALLED_LEAKS = ("git.example.test", "acme/widgets", "dummy-api-key-0000", "ZHVtbXk6ZHVtbXk=")


def _assert_redacted(message: str) -> None:
    assert "output: Fetching <url> and <url>" in message
    assert "<redacted>" in message
    for leak in STALLED_LEAKS:
        assert leak not in message


def test_local_launch_timeout_redacts_repository_urls_and_api_keys(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path, launch_timeout=1)
    (state_dir / "mode.json").write_text(json.dumps({"stall_output": STALLED_DIAGNOSTIC}), encoding="utf-8")

    with pytest.raises(RunnerOutage, match="launch timed out") as exc_info:
        runner.launch(_lane("lane-stalled-local"))
    _assert_redacted(str(exc_info.value))
    assert submission_uncertain(exc_info.value)


def test_remote_launch_timeout_redacts_repository_urls_and_api_keys(tmp_path: Path) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    (bot_state / "mode.json").write_text(json.dumps({"stall_output": STALLED_DIAGNOSTIC}), encoding="utf-8")

    with pytest.raises(RunnerOutage, match="timeout") as exc_info:
        _ssh_runner(tmp_path, transport, launch_timeout=1).launch(_lane("lane-stalled-remote"))
    assert submission_uncertain(exc_info.value)
    _assert_redacted(str(exc_info.value))


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ("fatal: could not read ssh://git@git.example.test/acme/widgets.git", "git.example.test"),
        ("fatal: could not read git+ssh://git.example.test/acme/widgets.git", "git.example.test"),
        ("fatal: could not read git://git.example.test/acme/widgets.git", "git.example.test"),
        ("fatal: could not read file:///srv/git/acme/widgets.git", "/srv/git/acme"),
        ("ERROR: Repository not found: git@git.example.test:acme/widgets.git", "git.example.test"),
        ("request failed x-api-key: dummy-api-key-0000", "dummy-api-key-0000"),
        ('request failed {"x-api-key": "dummy-api-key-0000"}', "dummy-api-key-0000"),
        ("env ANTHROPIC_API_KEY=dummy-api-key-0000", "dummy-api-key-0000"),
        ("Authorization: Bearer dummy-api-key-0000", "dummy-api-key-0000"),
    ],
)
def test_error_text_redacts_supported_repository_urls_and_api_keys(text: str, leak: str) -> None:
    assert leak not in _claude_cloud_exec._sanitize_error_text(text)


def _pr_commit(source: Path, branch: str) -> str:
    _git("checkout", "-q", "-b", branch, "main", cwd=source)
    (source / f"{branch}.txt").write_text(f"{branch}\n", encoding="utf-8")
    _git("add", ".", cwd=source)
    _git("commit", "-q", "-m", branch, cwd=source)
    sha = _git("rev-parse", "HEAD", cwd=source)
    _git("checkout", "-q", "main", cwd=source)
    return sha


WIDGETS_TAG = repository_binding_tag("Acme/Widgets")


def _export_tags(checkout: Path) -> dict[str, str]:
    refs = _git("for-each-ref", "--format=%(refname) %(objectname)", "refs/tags/factory-qa", cwd=checkout)
    return dict(line.split() for line in refs.splitlines())


def _cloud_workspace(checkout: Path, dest: Path) -> Path:
    bundle = dest.with_suffix(".bundle")
    _git("bundle", "create", bundle, "--glob=refs/heads/*", "--glob=refs/tags/*", "HEAD", cwd=checkout)
    _git("clone", "-q", bundle, dest)
    _git("remote", "remove", "origin", cwd=dest)
    return dest


@pytest.mark.parametrize("mode", ["local", "ssh"])
def test_cloud_workspace_without_origin_checks_out_the_lane_commit_from_the_brief(tmp_path: Path, mode: str) -> None:
    source, _ = _source_repo(tmp_path)
    first, second = _pr_commit(source, "pr-1"), _pr_commit(source, "pr-2")
    if mode == "local":
        runner, _ = _runner(tmp_path, source=source)
        checkout = runner.checkout_path_for("acme/widgets", "main")
    else:
        transport, _ = _bot_transport(tmp_path)
        runner = _ssh_runner(tmp_path, transport)
        checkout = tmp_path / "bot-work" / "qa-claude" / "checkouts" / "acme__widgets" / "main"

    runner.launch(replace(_lane("lane-1"), commits=(first,)))
    workspace = _cloud_workspace(checkout, tmp_path / "workspace-1")
    proc = run_exact_commit(workspace, first, tmp_path / "lane-worktree-1", repo="acme/widgets")
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "lane-worktree-1") == first
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == "main"

    runner.launch(replace(_lane("lane-2"), commits=(second,)))
    assert _export_tags(checkout) == {
        f"refs/tags/factory-qa/{second}": second, WIDGETS_TAG: _git("rev-parse", "main", cwd=source),
    }
    workspace = _cloud_workspace(checkout, tmp_path / "workspace-2")
    assert run_exact_commit(workspace, first, tmp_path / "wt", repo="acme/widgets").returncode
    proc = run_exact_commit(workspace, second, tmp_path / "lane-worktree-2", repo="ACME/Widgets")
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "lane-worktree-2") == second


@pytest.mark.parametrize("mode", ["local", "ssh"])
def test_project_tags_in_the_factory_qa_namespace_never_block_or_leak_into_the_export(
    tmp_path: Path, mode: str
) -> None:
    source, _ = _source_repo(tmp_path)
    first, second = _pr_commit(source, "pr-1"), _pr_commit(source, "pr-2")
    if mode == "local":
        runner, _ = _runner(tmp_path, source=source)
        checkout = runner.checkout_path_for("acme/widgets", "main")
    else:
        transport, _ = _bot_transport(tmp_path)
        runner = _ssh_runner(tmp_path, transport)
        checkout = tmp_path / "bot-work" / "qa-claude" / "checkouts" / "acme__widgets" / "main"

    base = _git("rev-parse", "main", cwd=source)
    runner.launch(replace(_lane("lane-1"), commits=(first,)))
    _git("tag", "factory-qa", "main", cwd=source)
    runner.launch(replace(_lane("lane-2"), commits=(second,)))
    assert _export_tags(checkout) == {f"refs/tags/factory-qa/{second}": second, WIDGETS_TAG: base}

    _git("tag", "-d", "factory-qa", cwd=source)
    _git("tag", "factory-qa/old-tag", "main", cwd=source)
    _git("tag", "factory-qa/pr-tag", first, cwd=source)
    _git("update-ref", repository_binding_tag("someone-else/fork"), "main", cwd=source)
    runner.launch(replace(_lane("lane-3"), commits=(first,)))
    assert _export_tags(checkout) == {f"refs/tags/factory-qa/{first}": first, WIDGETS_TAG: base}
    workspace = _cloud_workspace(checkout, tmp_path / "workspace")
    proc = run_exact_commit(workspace, first, tmp_path / "lane-worktree", repo="acme/widgets")
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "lane-worktree") == first


def test_helper_refuses_a_launch_commit_that_is_not_a_full_sha_before_any_git_call(tmp_path: Path) -> None:
    transport, state = _bot_transport(tmp_path)
    request = {
        "op": "launch",
        "repo": "acme/widgets",
        "base_ref": "main",
        "remote_url": str(_source_repo(tmp_path)[0]),
        "brief": "brief",
        "work_root": str(tmp_path / "bot-work" / "qa-claude"),
        "repo_cache": str(tmp_path / "bot-work" / "qa-claude" / "repos"),
        "lane_id": "lane-1",
        "commits": ["--upload-pack=touch /tmp/pwned"],
    }
    reply = _claude_cloud_exec.dispatch(request, environ=transport.environ, home=transport.home)
    assert (reply["ok"], reply["kind"]) == (False, "invalid_request")
    assert not (tmp_path / "bot-work").exists()
    assert _calls(state) == []


class _SignedFormUploads(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    storage: FakeStorage

    def do_POST(self) -> None:
        url = urlsplit(self.path)
        key = url.path.lstrip("/")
        body = self.rfile.read(int(self.headers["Content-Length"]))
        boundary = re.search(r"boundary=(\S+)", self.headers["Content-Type"]).group(1).encode()
        fields = {}
        for part in body.split(b"--" + boundary)[1:-1]:
            head, _, content = part.partition(b"\r\n\r\n")
            fields[re.search(rb'name="([^"]+)"', head).group(1).decode()] = content[:-2]
        signed = (parse_qs(url.query).get("up") == [SIGNATURE]
                  and fields.get("key") == key.encode() and fields.get("policy") == SIGNATURE.encode())
        if signed and "file" in fields:
            self.storage.objects[key] = fields["file"]
        self.send_response(204 if signed else 403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextlib.contextmanager
def _upload_store(tmp_path: Path) -> Iterator[tuple[FakeStorage, dict[str, str]]]:
    storage = FakeStorage()
    handler = type("Uploads", (_SignedFormUploads,), {"storage": storage})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "curl-shim"
    shim.mkdir()
    real = shutil.which("curl")
    assert real is not None
    (shim / "curl").write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"args = [arg.replace({STORE!r}, 'http://127.0.0.1:{server.server_address[1]}') for arg in sys.argv[1:]]\n"
        f"os.execv({real!r}, [{real!r}, '--silent', '--show-error', *args])\n",
        encoding="utf-8",
    )
    (shim / "curl").chmod(0o755)
    try:
        yield storage, {**GIT_ENV, "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}", "GIT_TERMINAL_PROMPT": "0"}
    finally:
        server.shutdown()
        server.server_close()


def _write_lane_result(folder: Path, facts: LaneFacts, tested: str) -> None:
    artifacts = []
    for scenario in facts.scenarios:
        for name in scenario.save:
            file = folder / scenario.id / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(f"{scenario.id}/{name}\n".encode())
            artifacts.append({"path": f"{scenario.id}/{name}", "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                              "size": file.stat().st_size})
    result = {
        "run_id": facts.run_id, "lane": facts.lane, "kind": facts.kind, "commit": tested,
        "base_commit": facts.base_commit, "status": "PASS", "artifacts": artifacts,
        "scenarios": [
            {"id": scenario.id, "criterion": scenario.criterion, "result": "verified", "findings": [],
             "artifacts": [entry for entry in artifacts if entry["path"].startswith(f"{scenario.id}/")]}
            for scenario in facts.scenarios
        ],
    }
    (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")


@pytest.mark.parametrize("mode", ["local", "ssh"])
def test_unattended_lane_without_origin_reaches_the_commit_and_stores_its_result(tmp_path: Path, mode: str) -> None:
    source, _ = _source_repo(tmp_path)
    sha = _pr_commit(source, "pr-1")
    if mode == "local":
        runner, _ = _runner(tmp_path, source=source)
        checkout = runner.checkout_path_for("acme/widgets", "main")
    else:
        transport, _ = _bot_transport(tmp_path)
        runner = _ssh_runner(tmp_path, transport)
        checkout = tmp_path / "bot-work" / "qa-claude" / "checkouts" / "acme__widgets" / "main"

    with _upload_store(tmp_path) as (storage, env):
        facts = replace(QA_FACTS, repo="acme/widgets", commit=sha)
        facts = replace(facts, links=links_for_lane(
            facts.run_id, facts.lane, pack_ids(facts.scenarios), 300, storage=storage, repo=facts.repo
        ))
        brief = render_qa_brief(facts, "claude-cloud")
        runner.launch(replace(_lane("lane-1", brief=brief), commits=(sha,)))

        workspace = _cloud_workspace(checkout, tmp_path / "workspace")
        swarm = tmp_path / "swarm"
        paths = {WORKTREE: tmp_path / "lane-worktree", f"/tmp/swarm-{facts.pr}": swarm}
        proc = run_brief_block(brief, "Exact commit", workspace, paths, env=env)
        assert proc.returncode == 0, proc.stderr
        tested = _git("rev-parse", "HEAD", cwd=tmp_path / "lane-worktree")
        assert tested == sha

        _write_lane_result(swarm / f"worker-{facts.lane}", facts, tested)
        proc = run_brief_block(brief, "Hand-over", workspace, paths, env=env)
        assert proc.returncode == 0, proc.stderr

    stored = qa_evidence.collect(facts.run_id, facts.lane, storage=storage, repo=facts.repo, ticket="42",
                                 root=tmp_path / "evidence")
    assert stored is not None
    assert (stored["status"], stored["commit"], stored["mismatches"]) == ("PASS", sha, [])
    lane = qa_evidence.lane_dir(tmp_path / "evidence", facts.repo, "42", facts.run_id, facts.lane)
    assert json.loads((lane / "result.json").read_bytes())["commit"] == sha


def _observing_runner(
    tmp_path: Path,
    kind: str,
    environments: EnvironmentMap,
    states: AccountStateReader | None = None,
    *,
    run: RunCommand = _default_run,
) -> tuple[ClaudeCloudRunner, Path]:
    if kind == "local":
        runner, state_dir = _runner(tmp_path, environments=environments, account_states=states, run=run)
    else:
        transport, state_dir = _bot_transport(tmp_path)
        runner = _ssh_runner(tmp_path, transport, environments=environments)
        runner._account_states = states
    runner.config = replace(runner.config, pool_observation=True)
    return runner, state_dir


def _fresh(runner: ClaudeCloudRunner) -> ClaudeCloudRunner:
    return ClaudeCloudRunner(
        runner.config,
        home=runner._home,
        environ=runner._environ,
        remote=runner._remote,
        transport=runner._transport,
        account_states=runner._account_states,
    )


def _markers_pool_member(runner: ClaudeCloudRunner, lane: Lane, launched: Launched) -> tuple[object, object]:
    lane_record = json.loads(runner._lane_marker(lane.lane_id).read_text(encoding="utf-8"))
    session_record = json.loads(runner._session_marker(launched.agent_id).read_text(encoding="utf-8"))
    return lane_record.get("pool_member"), session_record.get("pool_member")


def _synthetic_labels(runner: ClaudeCloudRunner, *accounts: str) -> dict[str, str]:
    key = (runner.config.work_root / "pool-observation.key").read_bytes()
    return claude_cloud._pool_labels(key, "acme/widgets", "qa-pool", accounts)


def _set_limited(state_dir: Path, *limited: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    mode = {"limited_config_dirs": [str(path) for path in limited]}
    (state_dir / "mode.json").write_text(json.dumps(mode), encoding="utf-8")


B_FIRST = {"syn_a": AccountState(score=0.1), "syn_b": AccountState(score=0.9)}
A_FIRST = {"syn_a": AccountState(score=0.9), "syn_b": AccountState(score=0.1)}


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_pool_member_label_names_only_the_accepting_member(tmp_path: Path, kind: str) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _observing_runner(tmp_path, kind, _pool(syn_a=account_a, syn_b=account_b))
        cases = {
            "lane-direct-b": (_pool(syn_a=account_a, syn_b=account_b), B_FIRST, ()),
            "lane-reversed-config": (_pool(syn_b=account_b, syn_a=account_a), B_FIRST, ()),
            "lane-a-refused-then-b": (_pool(syn_a=account_a, syn_b=account_b), A_FIRST, (account_a,)),
        }
        served: dict[str, str | None] = {}
        for lane_id, (pool, states, limited) in cases.items():
            runner.config = replace(runner.config, environments=pool)
            runner._account_states = _states(**states)
            _set_limited(state_dir, *limited)
            lane = _lane(lane_id, environment="qa-pool")
            launched = runner.launch(lane)
            served[lane_id] = launched.served_by
            assert _markers_pool_member(runner, lane, launched) == (launched.served_by, launched.served_by)

        assert _launch_accounts(state_dir) == [str(account_b), str(account_b), str(account_a), str(account_b)]
        labels = _synthetic_labels(runner, "syn-a", "syn-b")
        assert set(served.values()) == {labels["syn-b"]}
        assert labels["syn-a"] != labels["syn-b"]
        assert _claude_cloud_exec.POOL_MEMBER.fullmatch(labels["syn-b"])


@pytest.mark.parametrize("kind", ["local", "remote"])
@pytest.mark.parametrize("limited", [False, True], ids=["first", "after-limit"])
def test_pooled_signin_refusal_preserves_attempt_history(tmp_path: Path, kind: str, limited: bool) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    runner, state = _observing_runner(tmp_path, kind, _pool(acct_a=a, acct_b=b))
    (state / "mode.json").write_text(json.dumps({
        "limited_config_dirs": [str(a)] if limited else [],
        "launch_error": {"text": "Cloud sessions require a claude.ai sign-in"},
    }))
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(_lane(environment="qa-pool"))
    assert _launch_accounts(state) == ([str(a), str(b)] if limited else [str(a)])
    failure = claude_cloud.launch_failure_class(caught.value)
    assert failure == ("cli-rejected" if limited else "signin-refused")
    assert LAUNCH_FAILURE_PHASE[failure] == "possibly-submitted"
    assert claude_cloud.project_setup_failure(caught.value) is None


@pytest.mark.parametrize("kind", ["local", "remote"])
@pytest.mark.parametrize("limited", [False, True], ids=["first", "after-limit"])
def test_pooled_trust_prompt_attribution(tmp_path: Path, kind: str, limited: bool) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    runner, state = _observing_runner(tmp_path, kind, _pool(acct_a=a, acct_b=b))
    (state / "mode.json").write_text(json.dumps({
        "limited_config_dirs": [str(a)] if limited else [],
        "launch_error": {"text": PACKED_TRUST_PROMPT},
    }))
    with pytest.raises(LaunchFailed, match="workspace trust") as caught:
        runner.launch(_lane(environment="qa-pool"))
    assert _launch_accounts(state) == ([str(a), str(b)] if limited else [str(a)])
    failure = claude_cloud.launch_failure_class(caught.value)
    assert failure == ("unknown" if limited else "workspace-refused")
    assert LAUNCH_FAILURE_PHASE[failure] == ("unknown" if limited else "pre-invocation")


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_completed_trust_transcript_after_usage_limit_is_unknown(tmp_path: Path, kind: str) -> None:
    pool = _pool(acct_a=tmp_path / "a", acct_b=tmp_path / "b")
    runner, _ = _observing_runner(tmp_path, kind, pool)
    outputs = [
        subprocess.CompletedProcess([], 1, "usage limit reached", ""),
        subprocess.CompletedProcess([], 0, PACKED_TRUST_PROMPT, ""),
    ]
    target = runner if kind == "local" else _claude_cloud_exec
    with mock.patch.object(target, "_run_pty", side_effect=outputs) as run_pty:
        with pytest.raises(LaunchFailed, match="workspace trust") as caught:
            runner.launch(_lane(environment="qa-pool"))
    assert run_pty.call_count == 2
    assert claude_cloud.launch_failure_class(caught.value) == "unknown"


@pytest.mark.parametrize("reply", [
    _reply("trust_prompt"), _reply("cli_error", output=PACKED_TRUST_PROMPT), _reply("trust_prompt", first_account="yes"),
])
def test_legacy_pooled_prompt_without_account_history_is_unknown(tmp_path: Path, reply: Exchanged) -> None:
    pool = _pool(acct_a=tmp_path / "a", acct_b=tmp_path / "b")
    runner = _ssh_runner(tmp_path, _FakeTransport(reply=reply), environments=pool)
    with pytest.raises(LaunchFailed, match="workspace trust") as caught:
        runner.launch(_lane(environment="qa-pool"))
    assert claude_cloud.launch_failure_class(caught.value) == "unknown"


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_pool_fallback_counts_one_launch_per_lane(tmp_path: Path, kind: str) -> None:
    log: list[tuple[list[str], Mapping[str, str] | None]] = []
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _observing_runner(
            tmp_path, kind, _pool(syn_a=account_a, syn_b=account_b), _states(**A_FIRST), run=_recording_run(log)
        )
        _set_limited(state_dir, account_a)
        lane = _lane(environment="qa-pool")

        prepare = _claude_cloud_exec._prepare_checkout
        with mock.patch.object(_claude_cloud_exec, "_prepare_checkout", wraps=prepare) as prep:
            first = runner.launch(lane)
            again = runner.launch(lane)
            adopted = _fresh(runner).launch(lane)

        assert _launch_accounts(state_dir) == [str(account_a), str(account_b)]
        if kind == "local":
            assert _checkouts_prepared(log) == 1
        else:
            assert prep.call_count == 1
            assert len(_requests(runner._transport, "launch")) == 1  # type: ignore[arg-type]
        assert [path.name for path in (tmp_path / "work" / "lanes").glob("*.json")] == [
            runner._lane_marker(lane.lane_id).name
        ]
        assert first.served_by is not None
        assert again.served_by == adopted.served_by == first.served_by


def test_pool_observation_is_off_by_default(tmp_path: Path) -> None:
    assert ClaudeCloudConfig.from_env({}).pool_observation is False
    assert ClaudeCloudConfig.from_env({claude_cloud.POOL_OBSERVATION_ENV: "1"}).pool_observation is True
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, _ = _runner(
            tmp_path, environments=_pool(syn_a=account_a, syn_b=account_b), account_states=_states(**B_FIRST)
        )
        lane = _lane(environment="qa-pool")

        launched = runner.launch(lane)

        assert launched.served_by is None
        assert _markers_pool_member(runner, lane, launched) == (None, None)
        assert not (tmp_path / "work" / "pool-observation.key").exists()


def test_pool_labels_scope_by_project_and_membership_not_order(monkeypatch: pytest.MonkeyPatch) -> None:
    key = bytes(range(32))
    labels = claude_cloud._pool_labels
    base = labels(key, "acme/widgets", "qa-pool", ("syn-a", "syn-b"))
    grown = labels(key, "acme/widgets", "qa-pool", ("syn-a", "syn-b", "syn-c"))
    scope = base["syn-a"].split(".")[0]

    assert labels(key, "acme/widgets", "qa-pool", ("syn-b", "syn-a")) == base
    assert {label.split(".")[0] for label in base.values()} == {scope}
    assert all(grown[a].split(".")[0] != scope for a in base)
    assert labels(key, "acme/gadgets", "qa-pool", ("syn-a", "syn-b"))["syn-a"].split(".")[0] != scope
    assert labels(key, "acme/widgets", "qa-other", ("syn-a", "syn-b"))["syn-a"].split(".")[0] != scope
    assert labels(bytes(32), "acme/widgets", "qa-pool", ("syn-a", "syn-b")) != base
    for label in (*base.values(), *grown.values()):
        assert _claude_cloud_exec.POOL_MEMBER.fullmatch(label) and len(label) == 21
        assert "syn" not in label

    monkeypatch.setattr(claude_cloud, "_mac", lambda key, *parts: "0" * 64)
    assert labels(key, "acme/widgets", "qa-pool", ("syn-a", "syn-b")) == {}


@pytest.mark.parametrize(
    "member",
    [None, "0123456789.abcdefabcd", "SYN-B", ["0123456789.abcdefabcd"]],
    ids=["missing", "unknown", "malformed", "list"],
)
def test_remote_reply_member_is_kept_only_when_it_names_a_current_pool_label(
    tmp_path: Path, member: object
) -> None:
    account_a, account_b = tmp_path / "bot-claude-a", tmp_path / "bot-claude-b"
    reply = {**CANNED_OK["launch"], "config_dir": str(account_b)}
    if member is not None:
        reply["member"] = member
    transport = _CannedOpTransport({"launch": reply})
    runner = _ssh_runner(tmp_path, transport, environments=_pool(syn_a=account_a, syn_b=account_b))
    runner.config = replace(runner.config, pool_observation=True)
    runner._account_states = _states(**B_FIRST)
    lane = _lane(environment="qa-pool")

    launched = runner.launch(lane)

    [request] = _requests(transport, "launch")
    labels = _synthetic_labels(runner, "syn-a", "syn-b")
    assert [account["member"] for account in request["accounts"]] == [labels["syn-b"], labels["syn-a"]]
    assert launched.served_by is None
    assert _markers_pool_member(runner, lane, launched) == (None, None)


@pytest.mark.parametrize("case", ["single-account", "unreadable-key", "short-key", "all-refused"])
def test_pool_member_is_unknown_without_a_proven_label(tmp_path: Path, case: str) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        pool = {"qa-pool": str(account_a)} if case == "single-account" else _pool(syn_a=account_a, syn_b=account_b)
        runner, state_dir = _observing_runner(tmp_path, "local", pool, _states(**B_FIRST))
        key = tmp_path / "work" / "pool-observation.key"
        key.parent.mkdir(parents=True)
        if case == "unreadable-key":
            key.mkdir()
        elif case == "short-key":
            key.write_bytes(b"\0" * 16)
        elif case == "all-refused":
            _set_limited(state_dir, account_a, account_b)
        lane = _lane(environment="qa-pool")

        if case == "all-refused":
            with pytest.raises(UsageLimit):
                runner.launch(lane)
            assert not runner._lane_marker(lane.lane_id).exists()
            return
        launched = runner.launch(lane)

        assert launched.served_by is None
        assert _markers_pool_member(runner, lane, launched) == (None, None)


def test_adopted_lane_keeps_proven_label_or_stays_unknown(tmp_path: Path) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, state_dir = _observing_runner(
            tmp_path, "local", _pool(syn_a=account_a, syn_b=account_b), _states(**A_FIRST)
        )
        _set_limited(state_dir, account_a)
        lane = _lane(environment="qa-pool")
        launched = runner.launch(lane)
        label = _synthetic_labels(runner, "syn-a", "syn-b")["syn-b"]
        assert launched.served_by == label

        assert _fresh(runner).launch(lane).served_by == label
        runner._lane_marker(lane.lane_id).unlink()
        assert _fresh(runner).launch(lane).served_by == label

        for marker in (runner._lane_marker(lane.lane_id), runner._session_marker(launched.agent_id)):
            record = json.loads(marker.read_text(encoding="utf-8"))
            del record["pool_member"]
            marker.write_text(json.dumps(record), encoding="utf-8")
        legacy = _fresh(runner)
        assert legacy.launch(lane).served_by is None
        assert legacy.status(launched.agent_id) == "running"

        stopped = runner.launch(_lane("lane-2", environment="qa-pool"))
        runner.stop(stopped.agent_id)
        ended = json.loads(runner._session_marker(stopped.agent_id).read_text(encoding="utf-8"))
        assert (ended["state"], ended["pool_member"]) == ("ended", label)


def _set_pool_member(marker: Path, label: str | None) -> None:
    record = json.loads(marker.read_text(encoding="utf-8"))
    record.pop("pool_member", None)
    if label is not None:
        record["pool_member"] = label
    marker.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("lost", ["none", "lane", "session"])
def test_adopted_lane_is_unknown_and_copies_no_label_once_observation_is_disabled(
    tmp_path: Path, lost: str
) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, _ = _observing_runner(tmp_path, "local", _pool(syn_a=account_a, syn_b=account_b), _states(**B_FIRST))
        lane = _lane(environment="qa-pool")
        launched = runner.launch(lane)
        assert launched.served_by == _synthetic_labels(runner, "syn-a", "syn-b")["syn-b"]
        if lost == "lane":
            runner._lane_marker(lane.lane_id).unlink()
        elif lost == "session":
            runner._session_marker(launched.agent_id).unlink()
        runner.config = replace(runner.config, pool_observation=False)

        adopted = _fresh(runner).launch(lane)

        assert (adopted.agent_id, adopted.url) == (launched.agent_id, launched.url)
        assert adopted.served_by is None
        rebuilt = {"lane": runner._lane_marker(lane.lane_id), "session": runner._session_marker(launched.agent_id)}
        if lost != "none":
            assert "pool_member" not in json.loads(rebuilt[lost].read_text(encoding="utf-8"))


@pytest.mark.parametrize("first_adopter", ["observing", "not-observing"])
@pytest.mark.parametrize("kind", ["local", "remote"])
@pytest.mark.parametrize("lost", ["lane", "session"])
@pytest.mark.parametrize("conflict", ["other-label", "session-missing-label", "lane-missing-label"])
def test_adopted_lane_is_unknown_when_its_markers_disagree(
    tmp_path: Path, conflict: str, lost: str, kind: str, first_adopter: str
) -> None:
    with _sealed_accounts(tmp_path, "a", "b") as (account_a, account_b):
        runner, _ = _observing_runner(tmp_path, kind, _pool(syn_a=account_a, syn_b=account_b), _states(**B_FIRST))
        lane = _lane(environment="qa-pool")
        launched = runner.launch(lane)
        labels = _synthetic_labels(runner, "syn-a", "syn-b")
        assert launched.served_by == labels["syn-b"]
        lane_marker, session_marker = runner._lane_marker(lane.lane_id), runner._session_marker(launched.agent_id)
        if conflict == "other-label":
            _set_pool_member(session_marker, labels["syn-a"])
        elif conflict == "session-missing-label":
            _set_pool_member(session_marker, None)
        else:
            _set_pool_member(lane_marker, None)

        first = _fresh(runner)
        first.config = replace(first.config, pool_observation=first_adopter == "observing")
        adopted = first.launch(lane)

        assert (adopted.agent_id, adopted.url) == (launched.agent_id, launched.url)
        assert adopted.served_by is None

        (lane_marker if lost == "lane" else session_marker).unlink()
        for _ in range(2):
            readopted = _fresh(runner).launch(lane)
            assert (readopted.agent_id, readopted.served_by) == (launched.agent_id, None)
        assert _markers_pool_member(runner, lane, launched) == (None, None)


@pytest.mark.parametrize("case", ["kept", "legacy-receipt", "changed-membership"])
def test_remote_receipt_replay_keeps_the_proven_label_or_stays_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    account_a, account_b = tmp_path / "bot-claude-a", tmp_path / "bot-claude-b"
    dispatch_reply = transport.exchange
    lost: list[Exchanged] = []

    def _lose_the_first_launch_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        reply = dispatch_reply(argv, timeout=timeout, input=input)
        if json.loads(input)["op"] == "launch" and not lost:
            lost.append(reply)
            return Exchanged(255, b"", "Connection closed")
        return reply

    def _observing(environments: EnvironmentMap) -> ClaudeCloudRunner:
        runner = _ssh_runner(tmp_path, transport, target=target, environments=environments)
        runner.config = replace(runner.config, pool_observation=True)
        return runner

    monkeypatch.setattr(transport, "exchange", _lose_the_first_launch_reply)
    lane = _lane(environment="qa-pool")
    pool = _pool(syn_a=account_a, syn_b=account_b)
    with pytest.raises(RunnerOutage):
        _observing(pool).launch(lane)
    [receipt] = (tmp_path / "bot-work" / "qa-claude" / "launches").glob("*.json")
    if case == "legacy-receipt":
        record = json.loads(receipt.read_text(encoding="utf-8"))
        del record["member"]
        receipt.write_text(json.dumps(record), encoding="utf-8")
    if case == "changed-membership":
        pool = _pool(syn_a=account_a, syn_b=account_b, syn_c=tmp_path / "bot-claude-c")

    replay = _observing(pool)
    replay._account_states = lambda ids: {i: AccountState(paused=True) for i in ids}
    replayed = replay.launch(lane)

    assert replayed.agent_id == "session_01TestClaude0001"
    assert _launch_accounts(bot_state) == [str(account_a)]
    expected = _synthetic_labels(replay, "syn-a", "syn-b")["syn-a"] if case == "kept" else None
    assert replayed.served_by == expected


def test_helper_validates_launch_account_members_and_replays_legacy_receipts(tmp_path: Path) -> None:
    member = "0123456789.abcdefabcd"
    assert _claude_cloud_exec._parse_launch_accounts([{"member": member}, {}]) == (
        _claude_cloud_exec.LaunchAccount(member=member),
        _claude_cloud_exec.LaunchAccount(),
    )
    for bad in ("SYN-B", "0123456789.ABCDEFABCD", 7):
        with pytest.raises(_claude_cloud_exec._ExecError) as refused:
            _claude_cloud_exec._parse_launch_accounts([{"member": bad}])
        assert refused.value.kind == "invalid_request"

    legacy = {
        "lane_id": "lane-1", "session_id": "s", "url": "u", "machine": "m", "checkout": "c", "config_dir": None,
    }
    path = tmp_path / "receipt.json"
    for stored, replayed in ((legacy, None), ({**legacy, "member": member}, member), ({**legacy, "member": "x"}, None)):
        path.write_text(json.dumps(stored), encoding="utf-8")
        receipt = _claude_cloud_exec._read_launch_receipt(path, "lane-1")
        assert receipt is not None and receipt["member"] == replayed


def _brief_of(size: int, char: str) -> str:
    width = len(char.encode())
    head = "# QA lane 1 brief\n" + "x" * ((size - 18) % width)
    return head + char * ((size - len(head.encode())) // width)


@pytest.mark.parametrize("path", ["local", "helper"])
@pytest.mark.parametrize("char", ["a", "é", "𝄞"], ids=["ascii", "2-byte", "4-byte"])
@pytest.mark.parametrize("size", [131070, 131071, 131072, 131073])
def test_brief_cap_replay_refuses_before_spawn(tmp_path: Path, path: str, char: str, size: int) -> None:
    brief = _brief_of(size, char)
    assert len(brief.encode()) == size
    assert len(brief) < 131071 or char == "a"
    spawned: list[list[str]] = []

    def fake_run_pty(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        spawned.append(argv)
        return subprocess.CompletedProcess(argv, 0, MEASURED_780_TRANSCRIPT, "")

    transport, _state = _bot_transport(tmp_path)
    if path == "local":
        runner, _ = _runner(tmp_path, run_pty=fake_run_pty)
    else:
        runner = _ssh_runner(tmp_path, transport)
    lane = _lane(brief=brief)

    if size <= 131071:
        runner.launch(lane)
        if path == "local":
            [argv] = spawned
            assert argv[argv.index("--cloud") + 1] == brief
        else:
            assert _requests(transport, "launch")[0]["brief"] == brief
        return
    with pytest.raises(claude_cloud.BriefTooLarge) as refused:
        runner.launch(lane)
    assert str(refused.value) == f"brief is {size} bytes; one claude launch argument holds at most 131071"
    assert spawned == [] and [call for call in _calls(_state) if "-p" not in call["argv"]] == []
    assert _requests(transport, "launch") == []


def test_fresh_helper_lane_refuses_an_oversized_brief_without_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    dispatch = transport.exchange

    def lose_every_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        dispatch(argv, timeout=timeout, input=input)
        return Exchanged(255, b"", "Connection closed")

    monkeypatch.setattr(transport, "exchange", lose_every_reply)
    lane = _lane(brief=_brief_of(132615, "a"))

    for _ in range(3):
        with pytest.raises(claude_cloud.BriefTooLarge):
            _ssh_runner(tmp_path, transport, target=target).launch(lane)

    assert _requests(transport, "launch") == []
    assert [call for call in _calls(bot_state) if "-p" not in call["argv"]] == []


def test_helper_refusal_of_a_dispatched_lane_stops_later_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    dispatch = transport.exchange

    def drop_the_first_launch(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        if json.loads(input)["op"] == "launch" and not _requests(transport, "launch"):
            raise SystemExit("worker killed before the helper ran")
        return dispatch(argv, timeout=timeout, input=input)

    lane = _lane(brief=_brief_of(131071, "a"))
    monkeypatch.setattr(transport, "exchange", drop_the_first_launch)
    with pytest.raises(SystemExit):
        _ssh_runner(tmp_path, transport, target=target).launch(lane)
    monkeypatch.setattr(transport, "exchange", dispatch)
    grown = replace(lane, brief=lane.brief + "\ntrue")

    for _ in range(3):
        with pytest.raises(claude_cloud.BriefTooLarge):
            _ssh_runner(tmp_path, transport, target=target).launch(grown)

    assert [req["brief"] for req in _requests(transport, "launch")] == [grown.brief]
    assert [call for call in _calls(bot_state) if "-p" not in call["argv"]] == []


@pytest.mark.skipif(sys.platform != "linux", reason="MAX_ARG_STRLEN is a Linux bound")
def test_brief_cap_matches_execve_bound() -> None:
    true = shutil.which("true")
    assert true is not None
    assert subprocess.run([true, "x" * 131071], check=False).returncode == 0
    with pytest.raises(OSError) as refused:
        subprocess.run([true, "x" * 131072], check=False)
    assert refused.value.errno == errno.E2BIG
    claude_cloud.check_brief("x" * 131071)
    with pytest.raises(claude_cloud.BriefTooLarge):
        claude_cloud.check_brief("x" * 131072)


def test_helper_adopts_its_receipt_before_refusing_a_brief_that_no_longer_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    target = _bot_target(tmp_path)
    dispatch = transport.exchange

    def crash_before_the_reply_lands(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        dispatch(argv, timeout=timeout, input=input)
        raise SystemExit("worker killed")

    lane = _lane(brief=_brief_of(131071, "a"))
    monkeypatch.setattr(transport, "exchange", crash_before_the_reply_lands)
    with pytest.raises(SystemExit):
        _ssh_runner(tmp_path, transport, target=target).launch(lane)
    monkeypatch.setattr(transport, "exchange", dispatch)
    [receipt] = (tmp_path / "bot-work").rglob("launches/*.json")
    assert json.loads(receipt.read_text(encoding="utf-8"))["lane_id"] == lane.lane_id
    assert not (tmp_path / "work" / "sessions").exists()

    runner = _ssh_runner(tmp_path, transport, target=target)
    adopted = runner.launch(replace(lane, brief=lane.brief + "\ntrue"))
    runner.stop(adopted.agent_id)

    assert (adopted.agent_id, adopted.adopted) == ("session_01TestClaude0001", True)
    assert len([call for call in _calls(bot_state) if "-p" not in call["argv"]]) == 1
    assert len(_requests(transport, "stop")) == 1 and runner.status(adopted.agent_id) == "ended"


@pytest.mark.parametrize("path", ["local", "helper"])
def test_launch_reports_a_fresh_send_apart_from_an_adoption(tmp_path: Path, path: str) -> None:
    transport, bot_state = _bot_transport(tmp_path)

    def fresh() -> ClaudeCloudRunner:
        return _runner(tmp_path)[0] if path == "local" else _ssh_runner(tmp_path, transport)

    first = fresh()
    sent = first.launch(_lane())
    again = first.launch(_lane())
    replayed = fresh().launch(_lane())

    assert sent == again == replayed
    assert (sent.adopted, again.adopted, replayed.adopted) == (False, True, True)
    assert len(_calls(tmp_path / "cli-state" if path == "local" else bot_state)) == 1


@pytest.mark.parametrize(
    "environment,base,code,output,expected,phase",
    [
        ("unset", "main", 0, "", "config", "pre-invocation"),
        ("qa-prod", "missing", 0, "", "checkout", "pre-invocation"),
        ("qa-prod", "main", 1, PACKED_TRUST_PROMPT, "workspace-refused", "pre-invocation"),
        ("qa-prod", "main", 0, PACKED_TRUST_PROMPT + MEASURED_780_TRANSCRIPT, "unknown", "unknown"),
        ("qa-prod", "main", 1, "rejected", "cli-rejected", "possibly-submitted"),
        ("qa-prod", "main", 0, '{"ok":false}', "cli-rejected", "possibly-submitted"),
        ("qa-prod", "main", 0, "", "no-reply", "possibly-submitted"),
        ("qa-prod", "main", 0, '{"session_id":"bad","url":"invalid"}', "no-reply", "possibly-submitted"),
    ],
)
def test_local_launch_failure_class_per_branch(
    tmp_path: Path, environment: str, base: str, code: int, output: str, expected: str, phase: str,
) -> None:
    run_pty = mock.Mock(return_value=subprocess.CompletedProcess([], code, output, ""))
    runner, _ = _runner(tmp_path, run_pty=run_pty)
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(_lane(environment=environment, base_ref=base))
    assert run_pty.call_count == (0 if expected in ("config", "checkout") else 1)
    failure = claude_cloud.launch_failure_class(caught.value)
    assert failure == expected
    assert LAUNCH_FAILURE_PHASE[failure] == phase


@pytest.mark.parametrize(
    "reply,expected",
    [
        (Exchanged(255, b"", "Permission denied (publickey)."), "config"),
        (Exchanged(255, b'{"ok":true}', "Permission denied"), "unknown"),
        (_reply("git_error", stderr="no such branch"), "checkout"),
        (_reply("trust_prompt", output=PACKED_TRUST_PROMPT), "workspace-refused"),
        (_reply("trust_prompt", output=PACKED_TRUST_PROMPT + "View: https://example.invalid/"), "unknown"),
        (_reply("trust_prompt", session_id="session_private"), "unknown"),
        (_reply("cli_error", output="rejected"), "cli-rejected"),
        (Exchanged(0, b'{"ok":true}', ""), "no-reply"),
        (Exchanged(0, b"garbled", ""), "no-reply"),
        (Exchanged(127, b"", "failed"), "no-reply"),
        (Exchanged(0, b'{"ok":false,"error":"git_error"}', ""), "unknown"),
        (_reply("new_kind", error="workspace trust"), "unknown"),
    ],
)
def test_remote_launch_failure_class_per_helper_reply(tmp_path: Path, reply: Exchanged, expected: str) -> None:
    transport = _FakeTransport(reply=reply)
    runner, _ = _remote_runner(tmp_path, transport)
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(_lane(environment="ccpool_qa_prod_01"))
    assert len(_requests(transport, "launch")) == 1
    assert claude_cloud.launch_failure_class(caught.value) == expected


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize(
    "text,code,error",
    [("malformed", 0, LaunchFailed), ("rejected", 1, LaunchFailed), ("usage limit reached", 1, UsageLimit),
     ("503 Service Unavailable", 1, RunnerOutage)],
)
def test_launch_failure_class_never_claims_pre_invocation_after_the_provider_ran(
    tmp_path: Path, remote: bool, text: str, code: int, error: type[Exception],
) -> None:
    if remote:
        transport, state = _bot_transport(tmp_path)
        runner = _ssh_runner(tmp_path, transport)
    else:
        runner, state = _runner(tmp_path)
    (state / "mode.json").write_text(json.dumps({"launch_error": {"text": text, "code": code}}))
    with pytest.raises(error) as caught:
        runner.launch(_lane())
    assert len(_calls(state)) == 1
    failure = claude_cloud.launch_failure_class(caught.value)
    assert LAUNCH_FAILURE_PHASE[failure] != "pre-invocation"


def _refusing_runner(
    tmp_path: Path, kind: str, *, prefix: str = "syn",
) -> tuple[ClaudeCloudRunner, Path, tuple[Path, Path]]:
    a, b = tmp_path / f"{prefix}-dir-a", tmp_path / f"{prefix}-dir-b"
    pool = _pool(**{f"{prefix}_a": a, f"{prefix}_b": b})
    states = _states(**{f"{prefix}_a": B_FIRST["syn_a"], f"{prefix}_b": B_FIRST["syn_b"]})
    runner, state = _observing_runner(tmp_path, kind, pool, states)
    _refuse_workspace(state)
    return runner, state, (a, b)


def _refuse_workspace(state: Path, *limited: Path) -> None:
    mode = {"limited_config_dirs": [str(path) for path in limited], "launch_error": {"text": PACKED_TRUST_PROMPT}}
    (state / "mode.json").write_text(json.dumps(mode), encoding="utf-8")


def _refuse(runner: ClaudeCloudRunner, lane_id: str = "lane-1", expected: str | None = "workspace-refused") -> LaunchFailed:
    with pytest.raises(LaunchFailed, match="workspace trust") as caught:
        _fresh(runner).launch(_lane(lane_id, environment="qa-pool"))
    assert claude_cloud.project_setup_failure(caught.value) == expected
    return caught.value


def _refused_profile(runner: ClaudeCloudRunner, lane_id: str = "lane-1", **changed: str) -> str | None:
    asked = {"repo": "acme/widgets", "base_ref": "main", "environment": "qa-pool", **changed}
    return _fresh(runner).refused_profile(lane_id, **asked)


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_refused_profile_names_the_attempted_member_after_restart(tmp_path: Path, kind: str) -> None:
    runner, state, (_, b) = _refusing_runner(tmp_path, kind)
    _refuse(runner)
    assert _launch_accounts(state) == [str(b)]

    def reranked(_accounts: Sequence[str]) -> Mapping[str, AccountState]:
        raise AssertionError("the diagnostic must not read the ranking")

    runner._account_states = reranked
    assert _refused_profile(runner) == "syn-b"
    pool = runner.config.environments["qa-pool"]
    runner.config = replace(runner.config, environments={"qa-pool": tuple(reversed(pool))})
    assert _refused_profile(runner) == "syn-b"

    runner._account_states = _states(**B_FIRST)
    _refuse(runner)
    assert _refused_profile(runner) == "syn-b"


def _refused_profile_args(machines: Path, lane_id: str) -> list[str]:
    return [
        "refused-profile", "--lane", lane_id, "--repo", "acme/widgets", "--base", "main",
        "--environment", "qa-pool", "--machines", str(machines),
    ]


def _observing_env(work_root: Path, dirs: tuple[Path, Path]) -> dict[str, str]:
    pool = [{"account": name, "target": str(path)} for name, path in zip(("syn-a", "syn-b"), dirs)]
    return {
        WORK_ROOT_ENV: str(work_root),
        claude_cloud.POOL_OBSERVATION_ENV: "1",
        ENVIRONMENTS_ENV: json.dumps({"qa-pool": pool}),
    }


def test_refused_profile_operator_command(tmp_path: Path) -> None:
    runner, _, dirs = _refusing_runner(tmp_path, "local")
    _refuse(runner)
    _local_machines(tmp_path)
    machines, env_file = tmp_path / "machines.yml", tmp_path / "qa-cloud.env"
    values = _observing_env(tmp_path / "work", dirs)
    env_file.write_text("".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8")
    env_file.chmod(0o600)

    def ask(lane_id: str) -> tuple[int, str, str]:
        proc = subprocess.run(
            [
                sys.executable, "-m", "lib.qa_env", "exec", "--env-file", str(env_file), "--",
                sys.executable, "-W", "ignore", "-m", "lib.qa_runners.claude_cloud",
                *_refused_profile_args(machines, lane_id),
            ],
            cwd=Path(__file__).resolve().parents[1],
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home")},
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr

    assert ask("lane-1") == (0, "syn-b\n", "")
    assert ask("lane-other") == (1, "unknown\n", "")
    machines.write_text("orch_host: [", encoding="utf-8")
    assert ask("lane-1") == (1, "unknown\n", "")


def test_refused_profile_operator_command_resolves_the_ssh_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runner, _, dirs = _refusing_runner(tmp_path, "remote")
    machines = tmp_path / "machines.yml"
    text = MACHINES_PC.format(harnesses="      claude: claude-bot", alias="pc-wsl-{bot}")
    machines.write_text(text.replace("/home/{bot}/factory-work", str(tmp_path / "bot-work")), encoding="utf-8")
    _refuse(runner)
    for name, value in {**_observing_env(tmp_path / "work", dirs), "HOME": str(tmp_path / "home")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(claude_cloud.pwd, "getpwuid", lambda _uid: mock.Mock(pw_name="factory"))

    assert claude_cloud.main(_refused_profile_args(machines, "lane-1")) == 0
    assert claude_cloud.main(_refused_profile_args(machines, "lane-other")) == 1
    _local_machines(tmp_path)
    assert claude_cloud.main(_refused_profile_args(machines, "lane-1")) == 1
    assert capsys.readouterr().out.split() == ["syn-b", "unknown", "unknown"]


REFUSED_PROFILE_AMBIGUITIES = (
    "retargeted", "unmapped", "single-target", "member-removed", "member-added", "other-repo", "other-base",
    "other-host", "other-work-root", "key-lost", "missing", "malformed", "oversized", "symlink", "refused-on-both",
    "refused-then-unclear", "accepted", "session-marker", "after-usage-limit", "other-attempt", "copied-record",
)


@pytest.mark.parametrize("kind", ["local", "remote"])
@pytest.mark.parametrize("case", REFUSED_PROFILE_AMBIGUITIES)
def test_refused_profile_stays_unknown_when_ambiguous(tmp_path: Path, kind: str, case: str) -> None:
    runner, state, (a, b) = _refusing_runner(tmp_path, kind)
    if case == "after-usage-limit":
        _refuse_workspace(state, b)
        _refuse(runner, expected=None)
        assert _launch_accounts(state) == [str(b), str(a)]
        assert _refused_profile(runner) is None
        return
    _refuse(runner)
    assert _refused_profile(runner) == "syn-b"
    [record] = (tmp_path / "work" / "refusals").iterdir()
    lane_id, changed, environments = "lane-1", {}, None
    if case == "retargeted":
        environments = _pool(syn_a=a, syn_b=tmp_path / "elsewhere")
    elif case == "unmapped":
        environments = {}
    elif case == "single-target":
        environments = {"qa-pool": str(b)}
    elif case == "member-removed":
        environments = _pool(syn_a=a)
    elif case == "member-added":
        environments = _pool(syn_a=a, syn_b=b, syn_c=tmp_path / "c")
    elif case == "other-repo":
        changed = {"repo": "acme/gadgets"}
    elif case == "other-base":
        changed = {"base_ref": "dev"}
    elif case == "other-host":
        other = None if kind == "remote" else _bot_target(tmp_path)
        runner._remote = lambda: other
    elif case == "other-work-root":
        if kind == "local":
            shutil.copytree(tmp_path / "work", tmp_path / "moved")
            runner.config = replace(runner.config, work_root=tmp_path / "moved")
        else:
            moved = replace(_bot_target(tmp_path), workdir_root=str(tmp_path / "moved"))
            runner._remote = lambda: moved
    elif case == "key-lost":
        (tmp_path / "work" / "pool-observation.key").unlink()
    elif case == "missing":
        record.unlink()
    elif case == "malformed":
        record.write_text("{", encoding="utf-8")
    elif case == "oversized":
        record.write_text(record.read_text(encoding="utf-8") + " " * 4096, encoding="utf-8")
    elif case == "symlink":
        record.rename(tmp_path / "record.json")
        record.symlink_to(tmp_path / "record.json")
    elif case == "refused-on-both":
        runner._account_states = _states(**A_FIRST)
        _refuse(runner)
        assert _launch_accounts(state) == [str(b), str(a)]
        assert _refused_profile(runner) is None
        runner._account_states = _states(**B_FIRST)
        _refuse(runner)
    elif case == "refused-then-unclear":
        _refuse_workspace(state, b)
        _refuse(runner, expected=None)
    elif case in ("accepted", "session-marker"):
        (state / "mode.json").unlink()
        _fresh(runner).launch(_lane(environment="qa-pool"))
        if case == "session-marker":
            runner._lane_marker("lane-1").unlink()
    elif case == "other-attempt":
        lane_id = "lane-2"
    elif case == "copied-record":
        lane_id = "lane-2"
        shutil.copy(record, record.with_name(claude_cloud._lane_marker_name(lane_id)))
    if environments is not None:
        runner.config = replace(runner.config, environments=environments)

    assert _refused_profile(runner, lane_id, **changed) is None
    if case == "key-lost":
        assert not (tmp_path / "work" / "pool-observation.key").exists()


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_refused_profile_respects_observation_off(tmp_path: Path, kind: str) -> None:
    observing, _, _ = _refusing_runner(tmp_path, kind)
    off = _fresh(observing)
    off.config = replace(off.config, pool_observation=False)
    _refuse(off)
    assert _refused_profile(off) is None
    assert not (tmp_path / "work" / "refusals").exists()
    assert not (tmp_path / "work" / "pool-observation.key").exists()

    _refuse(observing)
    assert _refused_profile(observing) == "syn-b"
    assert _refused_profile(off) is None


def _host_files(work: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(work)): path.read_bytes()
        for path in work.rglob("*")
        if path.is_file() and path.relative_to(work).parts[0] != "checkouts"
    }


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_refusal_record_is_private_and_changes_nothing_else(
    tmp_path: Path, kind: str, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    lane_id, work = "CANARY-lane-7f3e", tmp_path / "work"
    observing, state, (_, b) = _refusing_runner(tmp_path, kind, prefix="CANARY")
    states = observing._account_states
    assert states is not None
    reads: list[Sequence[str]] = []

    def counted(accounts: Sequence[str]) -> Mapping[str, AccountState]:
        reads.append(accounts)
        return states(accounts)

    observing._account_states = counted
    off = _fresh(observing)
    off.config = replace(off.config, pool_observation=False)

    def outcome(runner: ClaudeCloudRunner) -> tuple[object, ...]:
        exc = _refuse(runner, lane_id)
        return type(exc), str(exc), vars(exc)

    unobserved, files_before = outcome(off), _host_files(work)
    assert outcome(observing) == unobserved
    assert len(reads) == 2
    assert _launch_accounts(state) == [str(b), str(b)]

    files = _host_files(work)
    name = f"refusals/{claude_cloud._lane_marker_name(lane_id)}"
    assert files.keys() - files_before.keys() == {"pool-observation.key", name}
    assert {path: files[path] for path in files_before} == files_before
    assert not list((work / "lanes").glob("*.json")) and not (work / "sessions").exists()
    assert (work / name).stat().st_mode & 0o777 == 0o600
    record = json.loads(files[name])
    assert record.pop("v") == 1
    assert record.keys() == {"attempt", "scope", "member", "binding"}
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in record.values())
    out, err = capfd.readouterr()
    for text in (files[name].decode(), out, err, caplog.text):
        assert "CANARY" not in text and str(tmp_path) not in text
    assert _refused_profile(observing, lane_id) == "CANARY-b"


@pytest.mark.parametrize("kind", ["local", "remote"])
@pytest.mark.parametrize("fault", ["blocked-directory", "disk-full", "unencodable-binding"])
def test_failed_refusal_record_keeps_the_original_refusal(tmp_path: Path, kind: str, fault: str) -> None:
    runner, _, (a, b) = _refusing_runner(tmp_path, kind)
    off = _fresh(runner)
    off.config = replace(off.config, pool_observation=False)
    original = _refuse(off)
    write = claude_cloud._write_json_if_absent

    def disk_full(path: Path, data: Mapping[str, object]) -> bool:
        if path.parent.name == "refusals":
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(path, data)

    if fault == "blocked-directory":
        (tmp_path / "work" / "refusals").write_text("", encoding="utf-8")
    elif fault == "unencodable-binding":
        runner.config = replace(runner.config, environments=_pool(syn_a=a, syn_b=f"{b}\udcff"))
    with mock.patch.object(claude_cloud, "_write_json_if_absent", disk_full if fault == "disk-full" else write):
        failed = _refuse(runner)
    assert (type(failed), str(failed), vars(failed)) == (type(original), str(original), vars(original))
    assert _refused_profile(runner) is None


def test_failed_conflict_record_never_leaves_the_earlier_profile(tmp_path: Path) -> None:
    runner, _, _ = _refusing_runner(tmp_path, "local")
    _refuse(runner)
    assert _refused_profile(runner) == "syn-b"
    runner._account_states = _states(**A_FIRST)
    with mock.patch.object(claude_cloud, "_write_json_if_absent", side_effect=OSError(errno.ENOSPC, "disk full")):
        _refuse(runner)
    assert _refused_profile(runner) is None


@pytest.mark.parametrize("kind", ["local", "remote"])
@pytest.mark.parametrize("base", ["no-such-base", "fix/http503"])
def test_a_missing_base_branch_is_named_wherever_the_launch_runs(tmp_path: Path, kind: str, base: str) -> None:
    if kind == "remote":
        transport, state = _bot_transport(tmp_path)
        runner = _ssh_runner(tmp_path, transport)
    else:
        runner, state = _runner(tmp_path)
    with pytest.raises(LaunchFailed, match="git fetch failed") as caught:
        runner.launch(_lane(base_ref=base))
    assert claude_cloud.project_setup_failure(caught.value) == "base-missing"
    assert claude_cloud.launch_failure_class(caught.value) == "checkout"
    assert _calls(state) == []


@pytest.mark.parametrize(
    "fields,error",
    [
        ({"subcommand": "rev-parse", "stderr": "fatal: couldn't find remote ref refs/heads/main"}, LaunchFailed),
        ({"subcommand": "fetch", "stderr": "fatal: couldn't find remote ref refs/heads/other"}, LaunchFailed),
        ({"subcommand": "fetch", "stderr": "fatal: couldn't find remote ref refs/heads/main\n"
                                           "error: 503 Service Unavailable"}, RunnerOutage),
    ],
)
def test_a_remote_git_error_that_does_not_prove_the_base_missing_is_untagged(
    tmp_path: Path, fields: dict[str, str], error: type[Exception],
) -> None:
    runner, _ = _remote_runner(tmp_path, _FakeTransport(reply=_reply("git_error", **fields)))
    with pytest.raises(error) as caught:
        runner.launch(_lane(environment="ccpool_qa_prod_01"))
    assert claude_cloud.project_setup_failure(caught.value) is None
