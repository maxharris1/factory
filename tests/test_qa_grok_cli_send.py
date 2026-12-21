from __future__ import annotations

import ast
import base64
import fcntl
import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from lib.qa_cloud import _TRIAL_CODE
from lib.qa_runners import Launched, LaunchFailed, RunnerOutage, registered, submission_uncertain
from lib.qa_runners.grok_cli_lifecycle import MAX_STATE_BYTES
from lib.qa_runners.grok_cli_plan import PROVIDER, CheckoutSpec, ChildProfile, LaunchPlan, PinRequest, plan
from lib.qa_runners.grok_cli_send import GrokCliSendConfig, GrokCliSender, SendCapabilities, SendCommand, build_send
from lib.qa_trial_profiles import environment_fingerprint
from tests.test_qa_grok_cli_plan import (
    NOW,
    _git,
    _proof,
    _target,
    git_fixture,  # noqa: F401
    profile_fixture,  # noqa: F401
)

ROOT = Path(__file__).resolve().parents[1]
_REAL_POPEN = subprocess.Popen
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_send.py"
BRIEF = "Verify personal subscription QA launch plan"
_FORBIDDEN_WORDS = ("push", "upload", "branch", "resume", "continue", "session", "transfer")
_DEFAULT_REPLY = {"id": "run-7292", "url": "https://grok.x.ai/runs/run-7292"}
_SECRET_SENTINEL = "xai-secret-stderr-sentinel-7292"
_DEFAULT_HELP = """Send a message to a Grok cloud agent

Usage: grok cloud send [OPTIONS] --model <MODEL> --message <MESSAGE>

Options:
      --model <MODEL>      Model to run
      --effort <EFFORT>    Reasoning effort
      --speed <SPEED>      Speed tier
  -m, --message <MESSAGE>  Message text, or '-' to read it from standard input
      --format <FORMAT>    Output format [possible values: text, json]
  -h, --help               Print help
"""


@pytest.fixture(autouse=True)
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    popen = subprocess.Popen

    def guarded_popen(args: Any, **kwargs: Any) -> Any:
        assert not kwargs.get("shell") and not kwargs.get("executable")
        assert kwargs["env"]["PATH"] == "/usr/bin:/bin"
        if args[0] == "git":
            if args[1] != "-C":
                calls.append(list(args))
                assert "push" not in args
                assert "safe.directory" not in " ".join(args)
                assert kwargs["stdin"] == subprocess.DEVNULL
                assert kwargs["env"]["GIT_CEILING_DIRECTORIES"] == str(Path(kwargs["cwd"]).parent)
                assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
                for key, value in (
                    ("GIT_CONFIG_NOSYSTEM", "1"),
                    ("GIT_TERMINAL_PROMPT", "0"),
                    ("GIT_OPTIONAL_LOCKS", "0"),
                    ("GIT_NO_LAZY_FETCH", "1"),
                ):
                    assert kwargs["env"][key] == value
        else:
            assert isinstance(args[0], str) and os.path.isabs(args[0]) and Path(args[0]).name == "grok"
            assert kwargs.get("close_fds") is True
            assert kwargs.get("start_new_session") is True
            assert set(kwargs["env"]) <= {
                "PATH",
                "GIT_TERMINAL_PROMPT",
                "GIT_OPTIONAL_LOCKS",
                "HOME",
                "GROK_HOME",
                "GIT_CONFIG_NOSYSTEM",
                "GIT_CONFIG_GLOBAL",
                "GIT_CONFIG_SYSTEM",
            }
        return popen(args, **kwargs)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("grok_cli_send must not replace the current process")

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    for name in ("execvp", "execvpe", "execv", "execve", "execl", "execlp", "execle", "execlpe"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _boom)
    return calls


class _FakeCli:
    def __init__(self, binary: Path, log_path: Path, scenario_path: Path) -> None:
        self.dir = log_path.parent
        self.binary = str(binary)
        self.log_path = log_path
        self.scenario_path = scenario_path

    def configure(self, scenario: dict[str, Any]) -> None:
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    def invocations(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.log_path)

    def probes(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.log_path.with_name("fake-grok-probes.jsonl"))


def _child_env(record: dict[str, Any]) -> dict[str, str]:
    return {k: v for k, v in record["env"].items() if k not in {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def fake_cli(tmp_path: Path) -> _FakeCli:
    fake_dir = tmp_path / "fake"
    scenario_path = fake_dir / "fake-grok-scenario.json"
    log_path = fake_dir / "fake-grok-invocations.jsonl"
    script = fake_dir / "bin/grok"
    script.parent.mkdir(parents=True)
    scenario_path.write_text(json.dumps({"stdout": json.dumps(_DEFAULT_REPLY)}), encoding="utf-8")
    body = f"""#!{sys.executable}
import base64, json, os, subprocess, sys, time
from pathlib import Path

SCENARIO = Path({str(scenario_path)!r})
LOG = Path({str(log_path)!r})
PROBES = LOG.with_name("fake-grok-probes.jsonl")
cfg = json.loads(SCENARIO.read_text(encoding="utf-8"))

def hold(kind):
    if not cfg.get("hold_dir"):
        return
    pidfile = Path(cfg["hold_dir"]) / f"{{kind}}-{{os.getpid()}}.pid"
    pidfile.with_suffix(".tmp").touch()
    pidfile.with_suffix(".tmp").rename(pidfile)
    deadline = time.monotonic() + 10
    while not pidfile.with_suffix(".release").exists() and time.monotonic() < deadline:
        time.sleep(0.01)

if sys.argv[1:] == ["cloud", "send", "--help"]:
    with PROBES.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"argv": sys.argv, "cwd": os.getcwd(), "env": dict(os.environ)}}) + "\\n")
    if not cfg.get("hold_send_only"):
        hold("probe")
    if cfg.get("help_grandchild_pidfile"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        Path(cfg["help_grandchild_pidfile"]).write_text(str(child.pid), encoding="utf-8")
    if cfg.get("help_stderr"):
        sys.stderr.buffer.write(str(cfg["help_stderr"]).encode("utf-8") * int(cfg.get("help_stderr_repeat", 1)))
        sys.stderr.buffer.flush()
    if cfg.get("help_sleep"):
        time.sleep(float(cfg["help_sleep"]))
    if cfg.get("help_b64"):
        sys.stdout.buffer.write(base64.b64decode(cfg["help_b64"]))
    else:
        sys.stdout.buffer.write(str(cfg.get("help", {_DEFAULT_HELP!r})).encode("utf-8") * int(cfg.get("help_repeat", 1)))
    sys.stdout.buffer.flush()
    raise SystemExit(int(cfg.get("help_exit", 0)))

hold("send")
if cfg.get("close_stdin_early"):
    os.close(0)
    stdin_bytes = b""
elif cfg.get("concurrent_stderr"):
    chunks = []
    err_chunk = str(cfg["concurrent_stderr"]).encode("utf-8")
    for _ in range(int(cfg.get("concurrent_stderr_chunks", 1))):
        sys.stderr.buffer.write(err_chunk)
        sys.stderr.buffer.flush()
        part = sys.stdin.buffer.read(4096)
        if part:
            chunks.append(part)
    chunks.append(sys.stdin.buffer.read())
    stdin_bytes = b"".join(chunks)
else:
    stdin_bytes = sys.stdin.buffer.read()

git_head = subprocess.run(
    ["git", "rev-parse", "HEAD"],
    check=True,
    capture_output=True,
    text=True,
).stdout.strip()

record = {{
    "argv": sys.argv,
    "cwd": os.getcwd(),
    "env": dict(os.environ),
    "stdin": stdin_bytes.decode("utf-8", errors="replace"),
    "stdin_len": len(stdin_bytes),
    "git_head": git_head,
}}
with LOG.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\\n")
    handle.flush()

if cfg.get("grandchild_pidfile"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(cfg["grandchild_pidfile"]).write_text(str(child.pid), encoding="utf-8")

if cfg.get("stderr"):
    sys.stderr.buffer.write(str(cfg["stderr"]).encode("utf-8") * int(cfg.get("stderr_repeat", 1)))
    sys.stderr.buffer.flush()

if cfg.get("sleep"):
    time.sleep(float(cfg["sleep"]))

if cfg.get("stdout_b64"):
    sys.stdout.buffer.write(base64.b64decode(cfg["stdout_b64"]))
    sys.stdout.buffer.flush()
elif cfg.get("stdout"):
    sys.stdout.buffer.write(str(cfg["stdout"]).encode("utf-8") * int(cfg.get("stdout_repeat", 1)))
    sys.stdout.buffer.flush()

raise SystemExit(int(cfg.get("exit_code", 0)))
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return _FakeCli(script, log_path, scenario_path)


@pytest.fixture
def work_root(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "work-root"
    path.mkdir()
    path.chmod(0o700)
    return path


def _config(binary: str, work_root: Path, *args: Any, **kwargs: Any) -> GrokCliSendConfig:
    return GrokCliSendConfig(binary, *args, work_root=work_root, **kwargs)


def _plan(
    spec: CheckoutSpec,
    profile: ChildProfile,
    request: PinRequest | None = None,
    *,
    now: int = NOW,
    brief: str = BRIEF,
) -> LaunchPlan:
    target = replace(_target(), brief=brief)
    result = plan(request or PinRequest("grok-4.7"), _proof(observed_at=now), target, now, spec, profile, {})
    assert isinstance(result, LaunchPlan)
    return result


def _base_spec(spec: CheckoutSpec) -> CheckoutSpec:
    repo = Path(spec.checkout_dir)
    _git(repo, "switch", "-c", "qa/base-1", spec.trusted_base)
    _git(repo, "push", "-u", "origin", "HEAD")
    return replace(spec, head=spec.trusted_base)


def _bare_remote(spec: CheckoutSpec) -> Path:
    url = _git(Path(spec.checkout_dir), "remote", "get-url", "origin")
    return Path(url.removeprefix("file://"))


def _remote_refs(spec: CheckoutSpec) -> str:
    return _git(_bare_remote(spec), "for-each-ref")


def _expected_assignment(launch_plan: LaunchPlan, *, kind: str, tested: str, brief: str = BRIEF) -> str:
    return "\n".join(
        (
            "lane: lane-7238",
            "repo: maxharris1/factory",
            "environment: factory-qa",
            f"branch: {launch_plan.branch}",
            f"kind: {kind}",
            f"tested commit: {tested}",
            f"trusted base: {launch_plan.trusted_base}",
            "Before any other step, run `git rev-parse HEAD` in the checkout and stop unless it prints the tested commit.",
            "Never push, upload a branch, transfer a session or continue another session.",
            "----- QA brief -----",
            brief,
        )
    )


@pytest.mark.parametrize("params", ["no-params", "effort-and-speed"])
@pytest.mark.parametrize("kind", ["head", "base"])
def test_build_send_head_and_base_command(
    kind: str,
    params: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
    work_root: Path,
) -> None:
    spec = _base_spec(git_fixture) if kind == "base" else git_fixture
    request = PinRequest("grok-4.7", "high", "fast") if params == "effort-and-speed" else PinRequest("grok-4.7")
    launch_plan = _plan(spec, profile_fixture, request)
    refs_before = _remote_refs(spec)

    command = build_send(launch_plan, _config(fake_cli.binary, work_root), now=NOW)

    assert isinstance(command, SendCommand)
    flags = ("--effort", "high", "--speed", "fast") if params == "effort-and-speed" else ()
    assert command.argv == (
        fake_cli.binary, "cloud", "send", "--model", "grok-4.7", *flags, "--message", "-", "--format", "json"
    )
    assert command.cwd == launch_plan.cwd
    assert command.env == dict(launch_plan.env)
    assert command.env["HOME"] == str(Path(profile_fixture.home).resolve())
    tested = git_fixture.trusted_base if kind == "base" else git_fixture.head
    assert command.stdin.decode("utf-8") == _expected_assignment(launch_plan, kind=kind, tested=tested)
    assert all(BRIEF not in token for token in command.argv)
    assert BRIEF not in repr(command) and "stdin" not in repr(command)
    for token in command.argv[1:]:
        assert token != "-m" and "=" not in token
        assert not any(word in token for word in _FORBIDDEN_WORDS)
    assert _remote_refs(spec) == refs_before
    assert fake_cli.invocations() == []
    assert all(call[0] == "git" and "push" not in call for call in git_calls)


@pytest.mark.parametrize("params", ["no-params", "effort-and-speed"])
@pytest.mark.parametrize("kind", ["head", "base"])
def test_send_head_and_base_argv_and_assignment(
    kind: str,
    params: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    work_root: Path,
) -> None:
    monkeypatch.setenv("XAI_API_KEY", "xai-ambient-secret-7292")
    spec = _base_spec(git_fixture) if kind == "base" else git_fixture
    request = PinRequest("grok-4.7", "high", "fast") if params == "effort-and-speed" else PinRequest("grok-4.7")
    launch_plan = _plan(spec, profile_fixture, request)
    refs_before = _remote_refs(spec)
    sender = GrokCliSender(_config(fake_cli.binary, work_root))

    launched = sender.send(launch_plan, now=NOW)

    assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
    assert launched.adopted is False
    assert launched.served_by is None
    probes = fake_cli.probes()
    assert [tuple(probe["argv"]) for probe in probes] == [(fake_cli.binary, "cloud", "send", "--help")]
    assert probes[0]["cwd"] == launch_plan.cwd
    assert _child_env(probes[0]) == dict(launch_plan.env)
    invocations = fake_cli.invocations()
    assert len(invocations) == 1
    seen = invocations[0]
    flags = ("--effort", "high", "--speed", "fast") if params == "effort-and-speed" else ()
    assert tuple(seen["argv"]) == (
        fake_cli.binary, "cloud", "send", "--model", "grok-4.7", *flags, "--message", "-", "--format", "json"
    )
    assert seen["cwd"] == launch_plan.cwd
    assert _child_env(seen) == dict(launch_plan.env)
    assert seen["env"]["HOME"] == str(Path(profile_fixture.home).resolve())
    assert seen["env"]["GROK_HOME"] == str(Path(profile_fixture.grok_home).resolve())
    tested = git_fixture.trusted_base if kind == "base" else git_fixture.head
    assert seen["stdin"] == _expected_assignment(launch_plan, kind=kind, tested=tested)
    assert seen["git_head"] == tested
    assert _remote_refs(spec) == refs_before
    assert all(call[0] == "git" and "push" not in call for call in git_calls)


def test_send_uses_wall_clock_when_now_omitted(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture, now=int(time.time()))
    sender = GrokCliSender(_config(fake_cli.binary, work_root))

    launched = sender.send(launch_plan)

    assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
    assert launched.adopted is False
    assert len(fake_cli.invocations()) == 1


def test_send_no_branch_upload_or_short_flags(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
    work_root: Path,
) -> None:
    sentinel = "PRIVATE-ASSIGNMENT-SENTINEL-7292"
    large_brief = f"{sentinel}\n" + ("a" * 140_000)
    launch_plan = _plan(git_fixture, profile_fixture, brief=large_brief)
    fake_cli.configure(
        {
            "stdout": json.dumps(_DEFAULT_REPLY),
            "concurrent_stderr": "progress-line\n" * 64,
            "concurrent_stderr_chunks": 16,
        }
    )
    refs_before = _remote_refs(git_fixture)
    sender = GrokCliSender(_config(fake_cli.binary, work_root, max_message_bytes=262144, timeout_seconds=10.0))

    launched = sender.send(launch_plan, now=NOW)

    assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
    assert launched.adopted is False
    invocations = fake_cli.invocations()
    assert len(invocations) == 1
    seen = invocations[0]
    assert seen["stdin"] == _expected_assignment(
        launch_plan, kind="head", tested=git_fixture.head, brief=large_brief
    )
    assert seen["stdin_len"] > 131_072
    assert sentinel not in repr(sender)
    for token in seen["argv"][1:]:
        assert token != "-m" and "=" not in token
        assert sentinel not in token
        assert not any(word in token for word in _FORBIDDEN_WORDS)
    assert _remote_refs(git_fixture) == refs_before
    assert all(call[0] == "git" and "push" not in call for call in git_calls)


def _new_commit(spec: CheckoutSpec, _tmp: Path) -> None:
    repo = Path(spec.checkout_dir)
    (repo / "file").write_text("drift")
    _git(repo, "commit", "-am", "drift")


def _untracked(spec: CheckoutSpec, _tmp: Path) -> None:
    (Path(spec.checkout_dir) / "stray").write_text("x")


def _other_branch_same_head(spec: CheckoutSpec, _tmp: Path) -> None:
    repo = Path(spec.checkout_dir)
    _git(repo, "switch", "-c", "qa/disposable-2")
    _git(repo, "push", "-u", "origin", "HEAD")


def _other_branch_other_head(spec: CheckoutSpec, _tmp: Path) -> None:
    repo = Path(spec.checkout_dir)
    _git(repo, "switch", "-c", "qa/disposable-3")
    (repo / "file").write_text("other")
    _git(repo, "commit", "-am", "other")
    _git(repo, "push", "-u", "origin", "HEAD")


def _remote_advanced(spec: CheckoutSpec, tmp: Path) -> None:
    remote = _git(Path(spec.checkout_dir), "remote", "get-url", "origin")
    other = tmp / "second-clone"
    _git(tmp, "clone", "-b", "qa/disposable-1", remote, str(other))
    (other / "file").write_text("remote")
    _git(other, "commit", "-am", "remote")
    _git(other, "push", "origin", "HEAD")


def _lane(launch_plan: LaunchPlan, **changes: object) -> LaunchPlan:
    return replace(launch_plan, lane=replace(launch_plan.lane, **changes))


def _env(launch_plan: LaunchPlan, *extra: tuple[str, str], **changes: str | None) -> LaunchPlan:
    env = {**dict(launch_plan.env), **changes}
    pairs = tuple((name, value) for name, value in env.items() if value is not None)
    return replace(launch_plan, env=(*pairs, *extra))


def _symlinked_home(launch_plan: LaunchPlan) -> LaunchPlan:
    real = Path(launch_plan.cwd).parent / "real-home"
    real.mkdir()
    link = Path(launch_plan.cwd).parent / "home-link"
    link.symlink_to(real)
    return _env(launch_plan, HOME=str(link))


def _blank_environment(launch_plan: LaunchPlan) -> LaunchPlan:
    return replace(
        _lane(launch_plan, environment_name=" "),
        environment_fingerprint=environment_fingerprint(PROVIDER, " "),
    )


_DRIFT: dict[str, Callable[[CheckoutSpec, Path], None]] = {
    "new-local-commit": _new_commit,
    "untracked-file": _untracked,
    "switched-branch-same-head": _other_branch_same_head,
    "switched-branch-other-head": _other_branch_other_head,
    "remote-branch-advanced": _remote_advanced,
}

_INVALID: dict[str, Callable[[LaunchPlan], tuple[object, object, object]]] = {
    "stale-observed-at": lambda p: (p, None, NOW + 10**6),
    "future-observed-at": lambda p: (replace(p, observed_at=NOW + 60), None, NOW),
    "non-finite-now": lambda p: (p, None, float("nan")),
    "fingerprint-mismatch": lambda p: (replace(p, environment_fingerprint="0" * 16), None, NOW),
    "environment-renamed": lambda p: (_lane(p, environment_name="other-qa"), None, NOW),
    "reordered-commits": lambda p: (_lane(p, commits=p.lane.commits[::-1]), None, NOW),
    "extra-commit": lambda p: (_lane(p, commits=(*p.lane.commits, "a" * 40)), None, NOW),
    "auto-model": lambda p: (_lane(p, model="grok-auto"), None, NOW),
    "latest-model": lambda p: (_lane(p, model="grok-4-latest"), None, NOW),
    "non-grok-model": lambda p: (_lane(p, model="gpt-5"), None, NOW),
    "missing-model": lambda p: (_lane(p, model=None), None, NOW),
    "unsupported-param": lambda p: (_lane(p, model_params=(("temperature", "1"),)), None, NOW),
    "duplicate-param": lambda p: (_lane(p, model_params=(("effort", "high"), ("effort", "low"))), None, NOW),
    "dash-param-value": lambda p: (_lane(p, model_params=(("effort", "-m"),)), None, NOW),
    "equals-param-value": lambda p: (_lane(p, model_params=(("effort", "a=b"),)), None, NOW),
    "api-key-env": lambda p: (replace(p, env=(*p.env, ("XAI_API_KEY", "x"))), None, NOW),
    "duplicate-env": lambda p: (replace(p, env=(*p.env, p.env[0])), None, NOW),
    "empty-env": lambda p: (replace(p, env=()), None, NOW),
    "home-is-cwd": lambda p: (_env(p, HOME=p.cwd, GROK_HOME=p.cwd), None, NOW),
    "grok-home-inside-cwd": lambda p: (_env(p, GROK_HOME=p.cwd + "/.grok"), None, NOW),
    "symlinked-home": lambda p: (_symlinked_home(p), None, NOW),
    "missing-grok-home": lambda p: (_env(p, GROK_HOME=None), None, NOW),
    "missing-path": lambda p: (_env(p, PATH=None), None, NOW),
    "widened-path": lambda p: (_env(p, PATH="/tmp:/usr/bin:/bin"), None, NOW),
    "git-prompt-enabled": lambda p: (_env(p, GIT_TERMINAL_PROMPT="1"), None, NOW),
    "system-config-enabled": lambda p: (_env(p, GIT_CONFIG_NOSYSTEM=None), None, NOW),
    "unapproved-git-config": lambda p: (_env(p, GIT_CONFIG_GLOBAL=p.cwd + "/.gitconfig"), None, NOW),
    "ld-preload-env": lambda p: (_env(p, ("LD_PRELOAD", "/tmp/evil.so")), None, NOW),
    "git-ssh-command-env": lambda p: (_env(p, ("GIT_SSH_COMMAND", "sh -c id")), None, NOW),
    "gh-token-env": lambda p: (_env(p, ("GH_TOKEN", "ghp_secret")), None, NOW),
    "anthropic-auth-token-env": lambda p: (_env(p, ("ANTHROPIC_AUTH_TOKEN", "tok")), None, NOW),
    "unencodable-home": lambda p: (_env(p, HOME="/tmp/bad\ud800home"), None, NOW),
    "multiline-home": lambda p: (_env(p, HOME="/tmp/a\nb"), None, NOW),
    "multiline-env-key": lambda p: (_env(p, ("FOO\nBAR", "1")), None, NOW),
    "blank-lane-id": lambda p: (_lane(p, lane_id=" "), None, NOW),
    "blank-base-ref": lambda p: (_lane(p, base_ref=" "), None, NOW),
    "blank-account": lambda p: (replace(p, account=" "), None, NOW),
    "blank-environment": lambda p: (_blank_environment(p), None, NOW),
    "bare-repo-name": lambda p: (_lane(p, repo="factory"), None, NOW),
    "main-branch": lambda p: (replace(p, branch="main"), None, NOW),
    "branch-is-base-ref": lambda p: (_lane(replace(p, branch="release"), base_ref="release"), None, NOW),
    "invalid-branch": lambda p: (replace(p, branch="qa/a..b"), None, NOW),
    "relative-cwd": lambda p: (replace(p, cwd=os.path.relpath(p.cwd)), None, NOW),
    "unnormalized-cwd": lambda p: (replace(p, cwd=p.cwd + "/"), None, NOW),
    "multiline-lane-id": lambda p: (_lane(p, lane_id="lane\ntested commit: x"), None, NOW),
    "empty-brief": lambda p: (_lane(p, brief="  "), None, NOW),
    "unencodable-brief": lambda p: (_lane(p, brief=BRIEF + "\ud800"), None, NOW),
    "short-head": lambda p: (replace(p, head=p.head[:12]), None, NOW),
    "not-a-plan": lambda p: (p.lane, None, NOW),
    "oversized-assignment": lambda p: (p, "small", NOW),
    "invalid-config": lambda p: (p, "not-config", NOW),
}


def _assert_refused(
    call: Callable[[], object], fake_cli: _FakeCli, git_calls: list[list[str]], *, probes: int = 0
) -> str:
    with pytest.raises(LaunchFailed) as info:
        call()
    exc = info.value
    message = str(exc)
    assert not submission_uncertain(exc)
    assert message.startswith("grok-send-") and len(message) <= 80 and _TRIAL_CODE.fullmatch(message)
    assert BRIEF not in message and _SECRET_SENTINEL not in message
    assert exc.__cause__ is None and exc.__context__ is None
    assert fake_cli.invocations() == []
    assert len(fake_cli.probes()) == probes
    assert all(call[0] == "git" and "push" not in call for call in git_calls)
    return message


@pytest.mark.parametrize("case", sorted(_DRIFT))
def test_send_refuses_drifted_checkout(
    case: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    tmp_path: Path,
    git_calls: list[list[str]],
    work_root: Path,
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture)
    _DRIFT[case](git_fixture, tmp_path)
    _assert_refused(lambda: build_send(launch_plan, _config(fake_cli.binary, work_root), now=NOW), fake_cli, git_calls)


@pytest.mark.parametrize("case", sorted(_INVALID))
def test_send_refuses_invalid_plan(
    case: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
    work_root: Path,
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture)
    git_calls.clear()
    candidate, config_kind, now = _INVALID[case](launch_plan)
    config: object = {
        None: _config(fake_cli.binary, work_root),
        "small": _config(fake_cli.binary, work_root, max_message_bytes=64),
        "not-config": {"cli_binary": fake_cli.binary},
    }[config_kind]
    _assert_refused(lambda: build_send(candidate, config, now=now), fake_cli, git_calls)
    assert git_calls == []


@pytest.mark.parametrize(
    "case",
    [
        "drift:new-local-commit",
        "drift:untracked-file",
        "drift:remote-branch-advanced",
        "invalid:stale-observed-at",
        "invalid:auto-model",
        "invalid:api-key-env",
        "invalid:environment-renamed",
        "invalid:oversized-assignment",
        "spawn:missing-binary",
    ],
)
def test_send_refuses_drifted_or_invalid_before_spawn(
    case: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    tmp_path: Path,
    git_calls: list[list[str]],
    work_root: Path,
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture)
    kind, name = case.split(":", 1)
    if kind == "drift":
        _DRIFT[name](git_fixture, tmp_path)
        sender = GrokCliSender(_config(fake_cli.binary, work_root))
        _assert_refused(lambda: sender.send(launch_plan, now=NOW), fake_cli, git_calls)
    elif kind == "invalid":
        candidate, config_kind, now = _INVALID[name](launch_plan)
        config = (
            _config(fake_cli.binary, work_root, max_message_bytes=64)
            if config_kind == "small"
            else _config(fake_cli.binary, work_root)
        )
        sender = GrokCliSender(config)
        _assert_refused(lambda: sender.send(candidate, now=now), fake_cli, git_calls)
    else:
        missing = tmp_path / "missing/grok"
        sender = GrokCliSender(_config(str(missing), work_root))
        code = _assert_refused(lambda: sender.send(launch_plan, now=NOW), fake_cli, git_calls)
        assert code == "grok-send-probe-spawn"


def _pid_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        fields = stat_path.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)
        if len(fields) == 2 and fields[1].lstrip().startswith("Z"):
            return True
    return False


_UNCERTAIN_CASES: list[tuple[str, dict[str, Any], dict[str, Any], str]] = [
    ("malformed-json", {"stdout": "{not-json"}, {}, "grok-send-malformed-reply"),
    ("empty-stdout", {"stdout": "   \n"}, {}, "grok-send-malformed-reply"),
    ("non-dict-json", {"stdout": '["run-1"]'}, {}, "grok-send-malformed-reply"),
    (
        "duplicate-key-json",
        {"stdout": '{"id":"run-1","id":"run-2","url":"https://grok.x.ai/runs/1"}'},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "nan-json",
        {"stdout": '{"id":"run-1","url":"https://grok.x.ai/runs/1","score":NaN}'},
        {},
        "grok-send-malformed-reply",
    ),
    ("generic-ok-json", {"stdout": '{"ok": true}'}, {}, "grok-send-malformed-reply"),
    (
        "missing-id",
        {"stdout": json.dumps({"url": "https://grok.x.ai/runs/1"})},
        {},
        "grok-send-malformed-reply",
    ),
    ("missing-url", {"stdout": json.dumps({"id": "run-1"})}, {}, "grok-send-malformed-reply"),
    (
        "bad-id-dotdot",
        {"stdout": json.dumps({"id": "run..1", "url": "https://grok.x.ai/runs/1"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-id-dash",
        {"stdout": json.dumps({"id": "-run-1", "url": "https://grok.x.ai/runs/1"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-http",
        {"stdout": json.dumps({"id": "run-1", "url": "http://grok.x.ai/runs/1"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-single-label",
        {"stdout": json.dumps({"id": "run-1", "url": "https://localhost/runs/1"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-userinfo",
        {"stdout": json.dumps({"id": "run-1", "url": "https://user:pass@grok.x.ai/runs/1"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-query",
        {"stdout": json.dumps({"id": "run-1", "url": "https://grok.x.ai/runs/1?token=secret"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-fragment",
        {"stdout": json.dumps({"id": "run-1", "url": "https://grok.x.ai/runs/1#frag"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-dotdot",
        {"stdout": json.dumps({"id": "run-1", "url": "https://grok.x.ai/runs/../admin"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-newline",
        {"stdout": json.dumps({"id": "run-1", "url": "https://grok.x.ai/runs/1\n"})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "bad-url-too-long",
        {"stdout": json.dumps({"id": "run-1", "url": "https://grok.x.ai/" + ("a" * 2040)})},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "non-utf8-stdout",
        {"stdout_b64": base64.b64encode(b"\xff\xfe" + _SECRET_SENTINEL.encode("utf-8")).decode("ascii")},
        {},
        "grok-send-malformed-reply",
    ),
    (
        "nonzero-exit-secret-stderr",
        {"exit_code": 1, "stdout": _SECRET_SENTINEL, "stderr": f"boom {_SECRET_SENTINEL}"},
        {},
        "grok-send-cli-failed",
    ),
    (
        "oversize-stdout",
        {"stdout": "x" * 256, "stdout_repeat": 10},
        {"max_output_bytes": 512},
        "grok-send-oversize",
    ),
    (
        "oversize-stderr",
        {"stdout": json.dumps(_DEFAULT_REPLY), "stderr": _SECRET_SENTINEL, "stderr_repeat": 40},
        {"max_output_bytes": 512},
        "grok-send-oversize",
    ),
    (
        "timeout-kills-process-group",
        {"sleep": 10.0, "stderr": _SECRET_SENTINEL},
        {"timeout_seconds": 3.0, "with_grandchild": True},
        "grok-send-timeout",
    ),
    (
        "early-stdin-close-large-payload",
        {"close_stdin_early": True, "stdout": json.dumps(_DEFAULT_REPLY), "exit_code": 0},
        {"large_brief": True},
        "grok-send-stdin-failed",
    ),
]


@pytest.mark.parametrize(
    ("scenario", "opts", "expected_code"),
    [pytest.param(scenario, opts, code, id=name) for name, scenario, opts, code in _UNCERTAIN_CASES],
)
def test_send_post_spawn_failures_are_uncertain_submission(
    scenario: dict[str, Any],
    opts: dict[str, Any],
    expected_code: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    tmp_path: Path,
    work_root: Path,
) -> None:
    brief = f"{BRIEF}\n" + ("b" * 140_000) if opts.get("large_brief") else BRIEF
    launch_plan = _plan(git_fixture, profile_fixture, brief=brief)
    configured = dict(scenario)
    pidfile = tmp_path / "grandchild.pid"
    if opts.get("with_grandchild"):
        configured["grandchild_pidfile"] = str(pidfile)
    fake_cli.configure(configured)
    sender = GrokCliSender(
        _config(
            fake_cli.binary,
            work_root,
            timeout_seconds=float(opts.get("timeout_seconds", 5.0)),
            max_output_bytes=int(opts.get("max_output_bytes", 65536)),
        )
    )

    with pytest.raises(RunnerOutage) as info:
        sender.send(launch_plan, now=NOW)

    exc = info.value
    message = str(exc)
    assert submission_uncertain(exc) is True
    assert message == expected_code
    assert len(message) <= 80 and _TRIAL_CODE.fullmatch(message)
    assert BRIEF not in message and _SECRET_SENTINEL not in message
    assert exc.__cause__ is None and exc.__context__ is None

    if opts.get("with_grandchild"):
        assert pidfile.exists()
        grandchild_pid = int(pidfile.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while not _pid_dead(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _pid_dead(grandchild_pid)


def test_send_keeps_approved_git_config(
    git_fixture: CheckoutSpec,
    tmp_path: Path,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    global_config = tmp_path / "approved/gitconfig"
    system_config = tmp_path / "approved/system-gitconfig"
    global_config.parent.mkdir()
    global_config.write_text("")
    system_config.write_text("")
    profile = ChildProfile(
        home=tmp_path / "profile/home",
        grok_home=tmp_path / "profile/grok_home",
        approved_git_config={"GIT_CONFIG_GLOBAL": global_config, "GIT_CONFIG_SYSTEM": system_config},
    )
    environ = {"GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_SYSTEM": str(system_config)}
    launch_plan = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, git_fixture, profile, environ)
    assert isinstance(launch_plan, LaunchPlan)

    command = build_send(launch_plan, _config(fake_cli.binary, work_root), now=NOW)

    assert command.env == dict(launch_plan.env)
    assert command.env["GIT_CONFIG_GLOBAL"] == str(global_config.resolve())
    assert command.env["GIT_CONFIG_SYSTEM"] == str(system_config.resolve())
    assert "GIT_CONFIG_NOSYSTEM" not in command.env


@pytest.mark.parametrize(
    ("binary", "limit", "kwargs"),
    [
        pytest.param("bin/grok", 100, {}, id="relative-binary"),
        pytest.param("/bin/grok\n", 100, {}, id="multiline-binary"),
        pytest.param("/bin/gr\x00ok", 100, {}, id="nul-binary"),
        pytest.param("/bin/grok\ud800", 100, {}, id="unencodable-binary"),
        pytest.param(None, 100, {}, id="missing-binary"),
        pytest.param("/bin/grok", 0, {}, id="zero-limit"),
        pytest.param("/bin/grok", True, {}, id="bool-limit"),
        pytest.param("/bin/grok", 100, {"timeout_seconds": 0}, id="zero-timeout"),
        pytest.param("/bin/grok", 100, {"timeout_seconds": -1.0}, id="negative-timeout"),
        pytest.param("/bin/grok", 100, {"timeout_seconds": float("nan")}, id="nan-timeout"),
        pytest.param("/bin/grok", 100, {"timeout_seconds": float("inf")}, id="inf-timeout"),
        pytest.param("/bin/grok", 100, {"timeout_seconds": True}, id="bool-timeout"),
        pytest.param("/bin/grok", 100, {"max_output_bytes": 0}, id="zero-output-cap"),
        pytest.param("/bin/grok", 100, {"max_output_bytes": -1}, id="negative-output-cap"),
        pytest.param("/bin/grok", 100, {"max_output_bytes": True}, id="bool-output-cap"),
        pytest.param("/bin/grok", 100, {"max_output_bytes": 1.5}, id="float-output-cap"),
        pytest.param("/bin/grok", 100, {"work_root": None}, id="missing-work-root"),
        pytest.param("/bin/grok", 100, {"work_root": ""}, id="empty-work-root"),
        pytest.param("/bin/grok", 100, {"work_root": "work-root"}, id="relative-work-root"),
        pytest.param("/bin/grok", 100, {"work_root": "/tmp/../work-root"}, id="dotdot-work-root"),
        pytest.param("/bin/grok", 100, {"work_root": "/"}, id="root-work-root"),
        pytest.param("/bin/grok", 100, {"work_root": "/tmp/a\nb"}, id="multiline-work-root"),
        pytest.param("/bin/grok", 100, {"work_root": 7}, id="int-work-root"),
    ],
)
def test_config_refuses_invalid_values(binary: object, limit: object, kwargs: dict[str, Any]) -> None:
    with pytest.raises(LaunchFailed, match=r"\Agrok-send-config\Z"):
        GrokCliSendConfig(binary, limit, **{"work_root": "/tmp/work-root", **kwargs})  # type: ignore[arg-type]


def test_sender_rejects_invalid_config_and_exposes_config() -> None:
    with pytest.raises(LaunchFailed, match=r"\Agrok-send-config\Z"):
        GrokCliSender({"cli_binary": "/bin/grok"})  # type: ignore[arg-type]
    cfg = GrokCliSendConfig("/bin/grok", work_root="/tmp/work-root")
    sender = GrokCliSender(cfg)
    assert sender.config == cfg
    assert cfg.work_root == Path("/tmp/work-root")
    with pytest.raises(AttributeError):
        sender.config = cfg  # type: ignore[misc]


def test_module_has_no_http_imports_and_is_unregistered() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    banned_modules = {"socket", "ssl", "urllib", "requests", "httpx", "aiohttp", "http"}
    banned_qualified = {"lib.grok_delivery", "lib.qa_runners.cursor_cloud"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            names = []
        for name in names:
            assert name.split(".")[0] not in banned_modules, name
            assert name not in banned_qualified, name
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
            assert not node.attr.startswith(("exec", "spawn", "system", "popen", "fork")), node.attr
    assert "grok-cli" not in registered()
    assert "grok_cli_send" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")


def _help(
    *, message: str | None = "Message text, or '-' to read it from standard input", drop: str = "", extra: str = ""
) -> str:
    lines = ["Usage: grok cloud send [OPTIONS]", "", "Options:"]
    for name in ("model", "effort", "speed", "format"):
        if name != drop:
            lines.append(f"      --{name} <{name.upper()}>  Set {name}")
    if message is not None:
        lines.append(f"  -m, --message <MESSAGE>  {message}")
    return "\n".join(lines) + "\n" + extra


def _symlink_to(target: Path, link: Path) -> Path:
    link.symlink_to(target)
    return link


def _symlinked_parent(work_root: Path) -> Path:
    inner = work_root / "inner"
    inner.mkdir(mode=0o700)
    return _symlink_to(work_root, work_root.parent / "parent-link") / "inner"


def _chmod(path: Path, mode: int) -> Path:
    path.chmod(mode)
    return path


def _foreign_owner(work_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: euid + 1)
    return work_root


def _regular_file(work_root: Path) -> Path:
    path = work_root.parent / "work-root-file"
    path.write_text("x")
    path.chmod(0o700)
    return path


_WORK_ROOT_CASES: dict[str, Callable[[Path, Path, pytest.MonkeyPatch], Path]] = {
    "missing": lambda w, _c, _m: w / "missing",
    "regular-file": lambda w, _c, _m: _regular_file(w),
    "symlink-dir": lambda w, _c, _m: _symlink_to(w, w.parent / "work-root-link"),
    "symlinked-parent": lambda w, _c, _m: _symlinked_parent(w),
    "mode-755": lambda w, _c, _m: _chmod(w, 0o755),
    "mode-770": lambda w, _c, _m: _chmod(w, 0o770),
    "sticky-1700": lambda w, _c, _m: _chmod(w, 0o1700),
    "read-only-500": lambda w, _c, _m: _chmod(w, 0o500),
    "foreign-owner": lambda w, _c, m: _foreign_owner(w, m),
    "inside-checkout": lambda _w, c, _m: _chmod(c / ".git", 0o700),
    "equal-checkout": lambda _w, c, _m: _chmod(c, 0o700),
    "encloses-checkout": lambda _w, c, _m: _chmod(c.parent, 0o700),
}

_PROBE_FAILURES: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    "timeout": ({"help_sleep": 10.0, "help_stderr": _SECRET_SENTINEL}, {"timeout_seconds": 3.0}, "probe-timeout"),
    "oversize-stdout": ({"help_repeat": 40}, {"max_output_bytes": 512}, "probe-oversize"),
    "oversize-stderr": (
        {"help_stderr": _SECRET_SENTINEL, "help_stderr_repeat": 40},
        {"max_output_bytes": 1024},
        "probe-oversize",
    ),
    "nonzero-exit": ({"help_exit": 2, "help_stderr": f"boom {_SECRET_SENTINEL}"}, {}, "probe-cli-failed"),
    "non-utf8": ({"help_b64": base64.b64encode(b"\xff--message -\xfe").decode("ascii")}, {}, "probe-malformed"),
    "empty": ({"help": " \n\t\n"}, {}, "probe-malformed"),
}

_UNSUPPORTED = "private-delivery-unavailable"
_NO_FLAGS = "send-flags-unavailable"
_EXAMPLES = "\nExamples:\n  --message -  Read the message from standard input\n"
_HELP_REFUSALS: dict[str, tuple[str, bool, str]] = {
    "argv-only-message": (_help(message="Message text to send"), False, _UNSUPPORTED),
    "stdin-without-dash": (_help(message="Message text. Omit to read from stdin"), False, _UNSUPPORTED),
    "negated-stdin": (_help(message="Message text; '-' for stdin is not supported"), False, _UNSUPPORTED),
    "dash-only-in-examples": (_help(message="Message text", extra=_EXAMPLES), False, _UNSUPPORTED),
    "dash-only-in-usage": (
        "Usage: grok cloud send --message - (reads standard input)\n\n" + _help(message="Message text"),
        False,
        _UNSUPPORTED,
    ),
    "short-flag-only": (
        _help(message=None) + "  -m <MESSAGE>  Message text, or '-' to read from standard input\n",
        False,
        _UNSUPPORTED,
    ),
    "missing-message": (_help(message=None), False, _UNSUPPORTED),
    "missing-model": (_help(drop="model"), False, _NO_FLAGS),
    "missing-format": (_help(drop="format"), False, _NO_FLAGS),
    "missing-requested-effort": (_help(drop="effort"), True, _NO_FLAGS),
    "missing-requested-speed": (_help(drop="speed"), True, _NO_FLAGS),
    "dash-as-separator": (_help(message="Message text - omit to read from stdin"), False, _UNSUPPORTED),
    "dash-and-stdin-unlinked": (
        _help(message="Use - for an empty message. Omit this option to read from stdin."),
        False,
        _UNSUPPORTED,
    ),
    "flag-in-unsupported-section": (
        _help(drop="speed", extra="\nUnsupported options:\n      --speed <SPEED>  Available only with local runs\n"),
        True,
        _NO_FLAGS,
    ),
    "flag-declared-unsupported": (
        _help(drop="speed") + "      --speed <SPEED>  Not supported by cloud send\n",
        True,
        _NO_FLAGS,
    ),
    "model-declared-unsupported": (
        _help(drop="model") + "      --model <MODEL>  Deprecated; ignored by cloud send\n",
        False,
        _NO_FLAGS,
    ),
    "dash-separator-stdin-if-omitted": (
        _help(message="Message text - read from stdin if omitted"),
        False,
        _UNSUPPORTED,
    ),
    "quoted-dash-stdin-when-omitted": (
        _help(message="Message text; '-' reads from stdin if the flag is omitted"),
        False,
        _UNSUPPORTED,
    ),
    "flag-declared-unavailable": (
        _help(drop="speed") + "      --speed <SPEED>  Unavailable for cloud send\n",
        True,
        _NO_FLAGS,
    ),
    "flag-declared-unavailable-single-space": (
        _help(drop="speed", extra=" --speed <SPEED> Unavailable for cloud send\n"),
        True,
        _NO_FLAGS,
    ),
    "flag-declared-not-applicable": (
        _help(drop="speed") + "      --speed <SPEED>  N/A for cloud send\n",
        True,
        _NO_FLAGS,
    ),
    "stdin-incompatible-with-json": (
        _help(message="Use '-' for stdin (incompatible with --format json)"),
        True,
        _UNSUPPORTED,
    ),
    "stdin-invalid-for-cloud-send": (
        _help(message="Passing '-' for stdin is invalid for cloud send"),
        True,
        _UNSUPPORTED,
    ),
    "flag-declared-invalid-single-space": (
        _help(drop="speed", extra=" --speed <SPEED> Invalid for cloud send\n"),
        True,
        _NO_FLAGS,
    ),
    "flag-declared-invalid": (
        _help(drop="speed") + "      --speed <SPEED>  Invalid for cloud send\n",
        True,
        _NO_FLAGS,
    ),
    "stdin-qualified-by-plain-words": (_help(message="Use - for stdin for text format"), True, _UNSUPPORTED),
    "stdin-or-text-output": (_help(message="Message text, or - for stdin or text output"), True, _UNSUPPORTED),
    "flag-qualified-by-plain-words": (
        _help(drop="speed") + "      --speed <SPEED>  Set speed for text output\n",
        True,
        _NO_FLAGS,
    ),
    "format-described-as-text": (
        _help(drop="format") + "      --format <FORMAT>  Text output format\n",
        False,
        _NO_FLAGS,
    ),
    "format-choices-exclude-json": (
        _help(drop="format") + "      --format <FORMAT>  Output format [possible values: text]\n",
        False,
        _NO_FLAGS,
    ),
    "speed-choices-exclude-requested": (
        _help(drop="speed") + "      --speed <SPEED>  Speed tier [possible values: slow, normal]\n",
        True,
        _NO_FLAGS,
    ),
}

_PRIVATE_DELIVERY_CASES = [
    *(pytest.param("work-root", name, id=f"work-root:{name}") for name in _WORK_ROOT_CASES),
    pytest.param("probe", "spawn", id="probe:spawn"),
    *(pytest.param("probe", name, id=f"probe:{name}") for name in _PROBE_FAILURES),
    *(pytest.param("help", name, id=f"help:{name}") for name in _HELP_REFUSALS),
]


@pytest.mark.parametrize(("kind", "name"), _PRIVATE_DELIVERY_CASES)
def test_private_delivery_refused_before_send(
    kind: str,
    name: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    tmp_path: Path,
    git_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = PinRequest("grok-4.7")
    binary, root, config_kwargs, probes = fake_cli.binary, work_root, {}, 1
    pidfile = tmp_path / "probe-grandchild.pid"
    if kind == "work-root":
        expected, probes = "work-root", 0
    elif kind == "probe" and name == "spawn":
        binary, expected, probes = str(tmp_path / "missing/grok"), "probe-spawn", 0
    elif kind == "probe":
        scenario, config_kwargs, expected = _PROBE_FAILURES[name]
        if name == "timeout":
            scenario = {**scenario, "help_grandchild_pidfile": str(pidfile)}
        fake_cli.configure(scenario)
    else:
        help_text, wants_params, expected = _HELP_REFUSALS[name]
        fake_cli.configure({"help": help_text})
        if wants_params:
            request = PinRequest("grok-4.7", "high", "fast")
    launch_plan = _plan(git_fixture, profile_fixture, request)
    if kind == "work-root":
        root = _WORK_ROOT_CASES[name](work_root, Path(launch_plan.cwd), monkeypatch)
    sender = GrokCliSender(_config(binary, root, **config_kwargs))

    code = _assert_refused(lambda: sender.send(launch_plan, now=NOW), fake_cli, git_calls, probes=probes)

    assert code == f"grok-send-{expected}"
    for probe in fake_cli.probes():
        assert probe["cwd"] == launch_plan.cwd
        assert _child_env(probe) == dict(launch_plan.env)
    if pidfile.exists():
        grandchild_pid = int(pidfile.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while not _pid_dead(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _pid_dead(grandchild_pid)


@pytest.mark.parametrize(
    "help_text",
    [
        pytest.param(_help(message="Message text. Use - to read it from stdin"), id="bare-dash-after-verb"),
        pytest.param(_help(message='Message text, or "-" for stdin'), id="double-quoted-dash"),
        pytest.param(
            _help(drop="speed") + "      --speed <SPEED>  Available for cloud send\n", id="speed-declared-available"
        ),
    ],
)
def test_private_delivery_accepts_linked_stdin_and_available_params(
    help_text: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    fake_cli.configure({"help": help_text})
    launch_plan = _plan(git_fixture, profile_fixture, PinRequest("grok-4.7", "high", "fast"))
    sender = GrokCliSender(_config(fake_cli.binary, work_root))

    assert sender.probe_send_capabilities(launch_plan, now=NOW) == SendCapabilities(
        True, True, True, frozenset({"effort", "speed"})
    )


def test_private_delivery_accepts_wrapped_stdin_help(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    wrapped = (
        "Options:\n"
        "      --model <MODEL>\n"
        "          Model to run\n"
        "  -m, --message <TEXT>\n"
        "          Message text. Pass '-' to read the\n"
        "          message from standard input\n"
        "      --format <FORMAT>  Output format\n"
    )
    fake_cli.configure({"help": wrapped, "stdout": json.dumps(_DEFAULT_REPLY)})
    launch_plan = _plan(git_fixture, profile_fixture)
    sender = GrokCliSender(_config(fake_cli.binary, work_root))

    assert sender.probe_send_capabilities(launch_plan, now=NOW) == SendCapabilities(True, True, True, frozenset())
    launched = sender.send(launch_plan, now=NOW)

    assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
    assert len(fake_cli.probes()) == 2
    assert all(probe["cwd"] == launch_plan.cwd for probe in fake_cli.probes())
    assert len(fake_cli.invocations()) == 1


_PRIVATE_BRIEF = "PRIVATE-BRIEF-SENTINEL-7352"
_SIGNED_URL = "https://storage.example.invalid/brief?X-Amz-Signature=SIGNED-URL-SENTINEL-7352"
_SESSION_MATERIAL = "SESSION-MATERIAL-SENTINEL-7352"
_PROVIDER_OUTPUT = "PROVIDER-OUTPUT-SENTINEL-7352"
_SENTINELS = (_PRIVATE_BRIEF, "SIGNED-URL-SENTINEL-7352", _SESSION_MATERIAL, _PROVIDER_OUTPUT)
_TAINT = f"{_PROVIDER_OUTPUT} {_SESSION_MATERIAL} {_SIGNED_URL}\n"
_TAINTED_CHOICES_HELP = (
    _help(drop="speed") + f"      --speed <SPEED>  Speed tier [possible values: fast, {_PROVIDER_OUTPUT}]\n"
)
_TAINTED_REPLY = {**_DEFAULT_REPLY, "session": _SESSION_MATERIAL, "output": _TAINT}


def _inspect_live_process(pid: int) -> bytes:
    proc = Path(f"/proc/{pid}")
    if proc.exists():
        return (proc / "cmdline").read_bytes() + b"\0" + (proc / "environ").read_bytes()
    with _REAL_POPEN(["ps", "-ww", "-o", "command=", "-p", str(pid)], stdout=subprocess.PIPE) as ps:
        return ps.communicate()[0]


@contextmanager
def _watch_held_processes(hold_dir: Path) -> Iterator[list[tuple[str, bytes]]]:
    listings: list[tuple[str, bytes]] = []
    errors: list[Exception] = []
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(0.01):
            for pidfile in hold_dir.glob("*.pid"):
                release = pidfile.with_suffix(".release")
                if release.exists():
                    continue
                kind, pid = pidfile.stem.split("-")
                try:
                    listings.append((kind, _inspect_live_process(int(pid))))
                except Exception as exc:
                    errors.append(exc)
                finally:
                    release.touch()

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield listings
    finally:
        stop.set()
        watcher.join()
        for pidfile in hold_dir.glob("*.pid"):
            pidfile.with_suffix(".release").touch()
    if errors:
        raise errors[0]


_LEAK_CASES: dict[str, tuple[dict[str, Any], dict[str, Any], type[Exception] | None, str]] = {
    "success": ({}, {}, None, ""),
    "probe-refused": (
        {"help": _help(message=f"Message text {_TAINT.strip()}")},
        {},
        LaunchFailed,
        "private-delivery-unavailable",
    ),
    "probe-failed": ({"help_exit": 2}, {}, LaunchFailed, "probe-cli-failed"),
    "send-nonzero-exit": ({"stdout": _TAINT, "exit_code": 1}, {}, RunnerOutage, "cli-failed"),
    "tainted-signed-url-reply": (
        {"stdout": json.dumps({**_TAINTED_REPLY, "url": _SIGNED_URL})},
        {},
        RunnerOutage,
        "malformed-reply",
    ),
    "oversize": (
        {"stdout": _TAINT, "stdout_repeat": 20, "stderr_repeat": 20},
        {"max_output_bytes": 1024},
        RunnerOutage,
        "oversize",
    ),
    "timeout": ({"sleep": 10.0}, {"timeout_seconds": 3.0}, RunnerOutage, "timeout"),
}


@pytest.mark.parametrize("name", _LEAK_CASES)
def test_sentinels_never_leak_to_process_listing_logs_errors_or_disk(
    name: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    tmp_path: Path,
    git_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    scenario, config_kwargs, error, code = _LEAK_CASES[name]
    hold_dir = fake_cli.dir / "hold"
    hold_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("GROK_SESSION_TOKEN", _SESSION_MATERIAL)
    monkeypatch.setenv("GROK_LAST_OUTPUT", _PROVIDER_OUTPUT)
    fake_cli.configure(
        {
            "help": _TAINTED_CHOICES_HELP,
            "help_stderr": _TAINT,
            "stdout": json.dumps(_TAINTED_REPLY),
            "stderr": _TAINT,
            **scenario,
            "hold_dir": str(hold_dir),
        }
    )
    received: dict[int, bytearray] = {}
    real_read = os.read

    def spy_read(fd: int, size: int) -> bytes:
        chunk = real_read(fd, size)
        received.setdefault(fd, bytearray()).extend(chunk)
        return chunk

    monkeypatch.setattr(os, "read", spy_read)
    caplog.set_level(logging.DEBUG)
    brief = f"{BRIEF}\n{_PRIVATE_BRIEF}\n{_SIGNED_URL}"
    launch_plan = _plan(git_fixture, profile_fixture, PinRequest("grok-4.7", "high", "fast"), brief=brief)
    sender = GrokCliSender(_config(fake_cli.binary, work_root, **{"timeout_seconds": 10.0, **config_kwargs}))
    surfaces: dict[str, str] = {}

    with _watch_held_processes(hold_dir) as listings:
        caps = sender.probe_send_capabilities(launch_plan, now=NOW)
        received.clear()
        if error is None:
            launched = sender.send(launch_plan, now=NOW)
            assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
            surfaces["launched"] = repr(launched)
        else:
            with pytest.raises(error, match=rf"\Agrok-send-{code}\Z") as info:
                sender.send(launch_plan, now=NOW)
            exc = info.value
            assert submission_uncertain(exc) is (error is RunnerOutage)
            assert exc.__cause__ is None and exc.__context__ is None
            surfaces["error"] = f"{exc.args!r} {exc!r} {''.join(traceback.format_exception(exc))}"

    sends = error is not LaunchFailed
    assert [kind for kind, _listing in listings] == ["probe", "probe", *["send"] * sends]
    assert all(fake_cli.binary.encode() in listing for _kind, listing in listings)
    provider_bytes = b"\n".join(received.values())
    assert _PROVIDER_OUTPUT.encode() in provider_bytes and _SESSION_MATERIAL.encode() in provider_bytes
    invocations = fake_cli.invocations()
    assert len(invocations) == sends
    assert all(_PRIVATE_BRIEF in seen["stdin"] and _SIGNED_URL in seen["stdin"] for seen in invocations)
    if name == "success":
        assert caps == SendCapabilities(True, True, True, frozenset({"effort", "speed"}))

    surfaces["listings"] = repr(listings)
    surfaces["git"] = repr(git_calls)
    surfaces["logs"] = caplog.text + "".join(repr(vars(record)) for record in caplog.records)
    surfaces["output"] = "".join(capfd.readouterr())
    surfaces["reprs"] = repr(
        (sender, sender.config, build_send(launch_plan, sender.config, now=NOW), caps, asdict(caps))
    )
    receipt = _receipt(work_root, launch_plan)
    expected = {receipt.parent, receipt.with_suffix(".lock")}
    if sends:
        expected.add(receipt)
    assert set(work_root.rglob("*")) == expected
    for path in tmp_path.rglob("*"):
        if not path.is_relative_to(fake_cli.dir):
            surfaces[str(path)] = f"{path} {path.read_bytes()!r}" if path.is_file() else str(path)
    leaks = [(where, item) for where, text in surfaces.items() for item in _SENTINELS if item in text]
    assert leaks == []


def _receipt(root: Path, launch: LaunchPlan) -> Path:
    stem = hashlib.sha256(launch.lane.lane_id.encode()).hexdigest()[:24]
    return root / "lanes" / f"{stem}.json"


def test_concurrent_submissions_and_worker_reconstruction_adopt_single_send(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _plan(git_fixture, profile_fixture)
    config = _config(fake_cli.binary, work_root)
    receipt = _receipt(work_root, launch)
    reply = {"stdout": json.dumps(_DEFAULT_REPLY)}
    fake_cli.configure({**reply, "hold_dir": str(fake_cli.dir), "hold_send_only": True})
    validated = threading.Event()

    def build_contender(*args: Any, **kwargs: Any) -> SendCommand:
        command = build_send(*args, **kwargs)
        validated.set()
        return command

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(GrokCliSender(config).send, launch, now=NOW)
        deadline = time.monotonic() + 10
        while not (pidfiles := list(fake_cli.dir.glob("send-*.pid"))):
            assert not first.done() and time.monotonic() < deadline
            time.sleep(0.01)
        try:
            monkeypatch.setattr("lib.qa_runners.grok_cli_send.build_send", build_contender)
            second = pool.submit(GrokCliSender(config).send, launch, now=NOW)
            assert validated.wait(5)
            pending = json.loads(receipt.read_bytes())
            with receipt.with_suffix(".lock").open() as lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            pidfiles[0].with_suffix(".release").touch()
        sent, adopted = first.result(), second.result()

    assert len(fake_cli.invocations()) == 1
    assert pending["state"] == "submitting"
    assert sent == adopted == Launched(_DEFAULT_REPLY["id"], _DEFAULT_REPLY["url"])
    assert sent.adopted is False and adopted.adopted is True
    assert json.loads(receipt.read_bytes()) == {
        "binding": pending["binding"],
        "state": "launched",
        "agent_id": sent.agent_id,
        "url": sent.url,
    }
    restarted = GrokCliSender(config).send(launch, now=NOW)
    assert restarted == sent and restarted.adopted is True
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 1


def test_spawn_failure_allows_retry(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _plan(git_fixture, profile_fixture)
    config = _config(fake_cli.binary, work_root)
    popen = subprocess.Popen

    def fail_send(argv: Any, **kwargs: Any) -> Any:
        if argv[0] == fake_cli.binary and "--help" not in argv:
            raise OSError
        return popen(argv, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", fail_send)
        with pytest.raises(LaunchFailed, match="grok-send-spawn"):
            GrokCliSender(config).send(launch, now=NOW)
    assert not _receipt(work_root, launch).exists()
    assert GrokCliSender(config).send(launch, now=NOW).adopted is False
    assert len(fake_cli.invocations()) == 1


@pytest.mark.parametrize("failure", ["cli-failed", "receipt-write"])
def test_reconstruction_preserves_uncertain_submission(
    failure: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _plan(git_fixture, profile_fixture)
    config = _config(fake_cli.binary, work_root)
    path = _receipt(work_root, launch)
    replace_file = os.replace

    def fail_commit(src: str, dst: str, **kwargs: Any) -> None:
        if dst == path.name and path.exists():
            raise OSError
        replace_file(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "receipt-write":
            patch.setattr(os, "replace", fail_commit)
        else:
            fake_cli.configure({"exit_code": 1})
        with pytest.raises(RunnerOutage, match=f"grok-send-{failure}") as info:
            GrokCliSender(config).send(launch, now=NOW)
    assert submission_uncertain(info.value)
    assert json.loads(path.read_bytes())["state"] == "submitting"

    fake_cli.configure({"stdout": json.dumps(_DEFAULT_REPLY)})
    with pytest.raises(RunnerOutage, match="grok-send-submission-unresolved") as info:
        GrokCliSender(config).send(launch, now=NOW)
    assert submission_uncertain(info.value)
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 1


def test_distinct_lane_attempts_cannot_adopt_each_other(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    first = _plan(git_fixture, profile_fixture, PinRequest("grok-4.7", "high", "fast"))
    second = _lane(first, lane_id="lane-7238-attempt-2")
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    one = sender.send(first, now=NOW)
    fake_cli.configure({"stdout": json.dumps({"id": "run-2", "url": "https://grok.x.ai/runs/run-2"})})
    two = sender.send(second, now=NOW)
    assert one.adopted is two.adopted is False
    assert one.agent_id != two.agent_id
    for launch, expected in ((first, one), (second, two)):
        assert json.loads(_receipt(work_root, launch).read_bytes())["agent_id"] == expected.agent_id
        replay = sender.send(launch, now=NOW)
        assert replay.adopted is True and replay == expected

    with pytest.raises(LaunchFailed, match="grok-send-receipt-binding-mismatch"):
        sender.send(_lane(first, model_params=()), now=NOW)
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 2


def test_receipt_requires_exact_plan_binding(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    launch = _plan(git_fixture, profile_fixture, PinRequest("grok-4.7", "high", "fast"))
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    sender.send(launch, now=NOW)
    path = _receipt(work_root, launch)
    receipt = json.loads(path.read_bytes())
    binding = receipt["binding"]
    assert binding == {
        "lane_id": launch.lane.lane_id,
        "provider": PROVIDER,
        "account": launch.account,
        "environment_fingerprint": launch.environment_fingerprint,
        "repo": launch.lane.repo,
        "branch": launch.branch,
        "head": launch.head,
        "trusted_base": launch.trusted_base,
        "model": launch.lane.model,
        "model_params": [list(pair) for pair in launch.lane.model_params],
    }
    for key in binding:
        changed = {**binding, key: [] if key == "model_params" else "different"}
        raw = json.dumps({**receipt, "binding": changed}).encode()
        path.write_bytes(raw)
        with pytest.raises(LaunchFailed, match="grok-send-receipt-binding-mismatch") as info:
            sender.send(launch, now=NOW)
        assert not submission_uncertain(info.value)
        assert path.read_bytes() == raw, key
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 1


def test_receipt_symlink_refusal_and_permissions(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
    tmp_path: Path,
) -> None:
    launch = _plan(git_fixture, profile_fixture)
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    sender.send(launch, now=NOW)
    path = _receipt(work_root, launch)
    for item in (path.parent, path.with_suffix(".lock"), path):
        assert stat.S_IMODE(item.stat().st_mode) == (0o700 if item.is_dir() else 0o600)
        target = item.rename(tmp_path / item.name)
        item.symlink_to(target)
        with pytest.raises(LaunchFailed):
            sender.send(launch, now=NOW)
        item.unlink()
        target.rename(item)
    path.unlink()
    path.mkdir()
    with pytest.raises(LaunchFailed):
        sender.send(launch, now=NOW)
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 1


def test_unreadable_receipt_stays_uncertain(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    work_root: Path,
) -> None:
    launch = _plan(git_fixture, profile_fixture)
    sender = GrokCliSender(_config(fake_cli.binary, work_root))
    sender.send(launch, now=NOW)
    path = _receipt(work_root, launch)
    raw = path.read_bytes()
    valid = json.loads(raw)
    for invalid in (
        b"[]", b"{", b"\xff", raw + b" " * MAX_STATE_BYTES,
        json.dumps({**valid, "agent_id": "../other"}).encode(),
        json.dumps({**valid, "url": "https://example.org/?private"}).encode(),
        json.dumps({**valid, "state": "unknown"}).encode(),
    ):
        path.write_bytes(invalid)
        with pytest.raises(RunnerOutage, match="grok-send-receipt-unreadable") as info:
            sender.send(launch, now=NOW)
        assert submission_uncertain(info.value)
        assert path.read_bytes() == invalid
    assert len(fake_cli.invocations()) == len(fake_cli.probes()) == 1
