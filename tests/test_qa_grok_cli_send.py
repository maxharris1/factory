from __future__ import annotations

import ast
import base64
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib.qa_cloud import _TRIAL_CODE
from lib.qa_runners import Launched, LaunchFailed, RunnerOutage, registered, submission_uncertain
from lib.qa_runners.grok_cli_plan import PROVIDER, CheckoutSpec, ChildProfile, LaunchPlan, PinRequest, plan
from lib.qa_runners.grok_cli_send import GrokCliSendConfig, GrokCliSender, SendCommand, build_send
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
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_send.py"
BRIEF = "Verify personal subscription QA launch plan"
_FORBIDDEN_WORDS = ("push", "upload", "branch", "resume", "continue", "session", "transfer")
_DEFAULT_REPLY = {"id": "run-7292", "url": "https://grok.x.ai/runs/run-7292"}
_SECRET_SENTINEL = "xai-secret-stderr-sentinel-7292"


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
        self.binary = str(binary)
        self.log_path = log_path
        self.scenario_path = scenario_path

    def configure(self, scenario: dict[str, Any]) -> None:
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    def invocations(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def fake_cli(tmp_path: Path) -> _FakeCli:
    scenario_path = tmp_path / "fake-grok-scenario.json"
    log_path = tmp_path / "fake-grok-invocations.jsonl"
    script = tmp_path / "bin/grok"
    script.parent.mkdir()
    scenario_path.write_text(json.dumps({"stdout": json.dumps(_DEFAULT_REPLY)}), encoding="utf-8")
    body = f"""#!{sys.executable}
import base64, json, os, subprocess, sys, time
from pathlib import Path

SCENARIO = Path({str(scenario_path)!r})
LOG = Path({str(log_path)!r})
cfg = json.loads(SCENARIO.read_text(encoding="utf-8"))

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

if cfg.get("sleep"):
    time.sleep(float(cfg["sleep"]))

if cfg.get("stderr"):
    sys.stderr.buffer.write(str(cfg["stderr"]).encode("utf-8") * int(cfg.get("stderr_repeat", 1)))
    sys.stderr.buffer.flush()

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
) -> None:
    spec = _base_spec(git_fixture) if kind == "base" else git_fixture
    request = PinRequest("grok-4.7", "high", "fast") if params == "effort-and-speed" else PinRequest("grok-4.7")
    launch_plan = _plan(spec, profile_fixture, request)
    refs_before = _remote_refs(spec)

    command = build_send(launch_plan, GrokCliSendConfig(fake_cli.binary), now=NOW)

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
) -> None:
    monkeypatch.setenv("XAI_API_KEY", "xai-ambient-secret-7292")
    spec = _base_spec(git_fixture) if kind == "base" else git_fixture
    request = PinRequest("grok-4.7", "high", "fast") if params == "effort-and-speed" else PinRequest("grok-4.7")
    launch_plan = _plan(spec, profile_fixture, request)
    refs_before = _remote_refs(spec)
    sender = GrokCliSender(GrokCliSendConfig(fake_cli.binary))

    launched = sender.send(launch_plan, now=NOW)

    assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
    assert launched.adopted is False
    assert launched.served_by is None
    invocations = fake_cli.invocations()
    assert len(invocations) == 1
    seen = invocations[0]
    flags = ("--effort", "high", "--speed", "fast") if params == "effort-and-speed" else ()
    assert tuple(seen["argv"]) == (
        fake_cli.binary, "cloud", "send", "--model", "grok-4.7", *flags, "--message", "-", "--format", "json"
    )
    assert seen["cwd"] == launch_plan.cwd
    assert {k: v for k, v in seen["env"].items() if k != "LC_CTYPE"} == dict(launch_plan.env)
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
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture, now=int(time.time()))
    sender = GrokCliSender(GrokCliSendConfig(fake_cli.binary))

    launched = sender.send(launch_plan)

    assert launched == Launched(agent_id="run-7292", url="https://grok.x.ai/runs/run-7292")
    assert launched.adopted is False
    assert len(fake_cli.invocations()) == 1


def test_send_no_branch_upload_or_short_flags(
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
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
    sender = GrokCliSender(GrokCliSendConfig(fake_cli.binary, max_message_bytes=262144, timeout_seconds=10.0))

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


def _assert_refused(call: Callable[[], object], fake_cli: _FakeCli, git_calls: list[list[str]]) -> str:
    with pytest.raises(LaunchFailed) as info:
        call()
    exc = info.value
    message = str(exc)
    assert not submission_uncertain(exc)
    assert message.startswith("grok-send-") and len(message) <= 80 and _TRIAL_CODE.fullmatch(message)
    assert BRIEF not in message and exc.__cause__ is None and exc.__context__ is None
    assert fake_cli.invocations() == []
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
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture)
    _DRIFT[case](git_fixture, tmp_path)
    _assert_refused(lambda: build_send(launch_plan, GrokCliSendConfig(fake_cli.binary), now=NOW), fake_cli, git_calls)


@pytest.mark.parametrize("case", sorted(_INVALID))
def test_send_refuses_invalid_plan(
    case: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: _FakeCli,
    git_calls: list[list[str]],
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture)
    git_calls.clear()
    candidate, config_kind, now = _INVALID[case](launch_plan)
    config: object = {
        None: GrokCliSendConfig(fake_cli.binary),
        "small": GrokCliSendConfig(fake_cli.binary, max_message_bytes=64),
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
) -> None:
    launch_plan = _plan(git_fixture, profile_fixture)
    kind, name = case.split(":", 1)
    if kind == "drift":
        _DRIFT[name](git_fixture, tmp_path)
        sender = GrokCliSender(GrokCliSendConfig(fake_cli.binary))
        _assert_refused(lambda: sender.send(launch_plan, now=NOW), fake_cli, git_calls)
    elif kind == "invalid":
        candidate, config_kind, now = _INVALID[name](launch_plan)
        config = (
            GrokCliSendConfig(fake_cli.binary, max_message_bytes=64)
            if config_kind == "small"
            else GrokCliSendConfig(fake_cli.binary)
        )
        sender = GrokCliSender(config)
        _assert_refused(lambda: sender.send(candidate, now=now), fake_cli, git_calls)
    else:
        missing = tmp_path / "missing/grok"
        sender = GrokCliSender(GrokCliSendConfig(str(missing)))
        code = _assert_refused(lambda: sender.send(launch_plan, now=NOW), fake_cli, git_calls)
        assert code == "grok-send-spawn"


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
        {"timeout_seconds": 0.5, "with_grandchild": True},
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
) -> None:
    brief = f"{BRIEF}\n" + ("b" * 140_000) if opts.get("large_brief") else BRIEF
    launch_plan = _plan(git_fixture, profile_fixture, brief=brief)
    configured = dict(scenario)
    pidfile = tmp_path / "grandchild.pid"
    if opts.get("with_grandchild"):
        configured["grandchild_pidfile"] = str(pidfile)
    fake_cli.configure(configured)
    sender = GrokCliSender(
        GrokCliSendConfig(
            fake_cli.binary,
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
    git_fixture: CheckoutSpec, tmp_path: Path, fake_cli: _FakeCli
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

    command = build_send(launch_plan, GrokCliSendConfig(fake_cli.binary), now=NOW)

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
    ],
)
def test_config_refuses_invalid_values(binary: object, limit: object, kwargs: dict[str, Any]) -> None:
    with pytest.raises(LaunchFailed, match=r"\Agrok-send-config\Z"):
        GrokCliSendConfig(binary, limit, **kwargs)  # type: ignore[arg-type]


def test_sender_rejects_invalid_config_and_exposes_config() -> None:
    with pytest.raises(LaunchFailed, match=r"\Agrok-send-config\Z"):
        GrokCliSender({"cli_binary": "/bin/grok"})  # type: ignore[arg-type]
    cfg = GrokCliSendConfig("/bin/grok")
    sender = GrokCliSender(cfg)
    assert sender.config == cfg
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
