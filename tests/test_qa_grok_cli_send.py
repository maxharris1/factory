from __future__ import annotations

import ast
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from lib.qa_cloud import _TRIAL_CODE
from lib.qa_runners import LaunchFailed, registered
from lib.qa_runners.grok_cli_plan import PROVIDER, CheckoutSpec, ChildProfile, LaunchPlan, PinRequest, plan
from lib.qa_runners.grok_cli_send import GrokCliSendConfig, SendCommand, build_send
from lib.qa_trial_profiles import environment_fingerprint
from tests.test_qa_grok_cli_plan import (  # noqa: F401 - git_calls is an autouse fixture
    NOW,
    _git,
    _proof,
    _target,
    git_calls,
    git_fixture,
    profile_fixture,
)

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_send.py"
BRIEF = "Verify personal subscription QA launch plan"
_FORBIDDEN_WORDS = ("push", "upload", "branch", "resume", "continue", "session", "transfer")


@pytest.fixture
def fake_cli(tmp_path: Path) -> tuple[str, Path]:
    marker = tmp_path / "fake-cli-ran"
    script = tmp_path / "bin/grok"
    script.parent.mkdir()
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    return str(script), marker


def _plan(spec: CheckoutSpec, profile: ChildProfile, request: PinRequest | None = None) -> LaunchPlan:
    result = plan(request or PinRequest("grok-4.7"), _proof(), _target(), NOW, spec, profile, {})
    assert isinstance(result, LaunchPlan)
    return result


def _base_spec(spec: CheckoutSpec) -> CheckoutSpec:
    repo = Path(spec.checkout_dir)
    _git(repo, "switch", "-c", "qa/base-1", spec.trusted_base)
    _git(repo, "push", "-u", "origin", "HEAD")
    return replace(spec, head=spec.trusted_base)


def _remote_refs(spec: CheckoutSpec) -> str:
    return _git(Path(spec.checkout_dir), "ls-remote", "origin")


@pytest.mark.parametrize("params", ["no-params", "effort-and-speed"])
@pytest.mark.parametrize("kind", ["head", "base"])
def test_build_send_head_and_base_command(
    kind: str,
    params: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: tuple[str, Path],
    git_calls: list[list[str]],
) -> None:
    binary, marker = fake_cli
    spec = _base_spec(git_fixture) if kind == "base" else git_fixture
    request = PinRequest("grok-4.7", "high", "fast") if params == "effort-and-speed" else PinRequest("grok-4.7")
    launch_plan = _plan(spec, profile_fixture, request)
    refs_before = _remote_refs(spec)

    command = build_send(launch_plan, GrokCliSendConfig(binary), now=NOW)

    assert isinstance(command, SendCommand)
    flags = ("--effort", "high", "--speed", "fast") if params == "effort-and-speed" else ()
    assert command.argv == (
        binary, "cloud", "send", "--model", "grok-4.7", *flags, "--message", "-", "--format", "json"
    )
    assert command.cwd == launch_plan.cwd
    assert command.env == dict(launch_plan.env)
    assert command.env["HOME"] == str(Path(profile_fixture.home).resolve())
    tested = git_fixture.trusted_base if kind == "base" else git_fixture.head
    assert command.stdin.decode("utf-8") == "\n".join(
        (
            "lane: lane-7238",
            "repo: maxharris1/factory",
            "environment: factory-qa",
            f"branch: {launch_plan.branch}",
            f"kind: {kind}",
            f"tested commit: {tested}",
            f"trusted base: {git_fixture.trusted_base}",
            "Before any other step, run `git rev-parse HEAD` in the checkout and stop unless it prints the tested commit.",
            "Never push, upload a branch, transfer a session or continue another session.",
            "----- QA brief -----",
            BRIEF,
        )
    )
    assert all(BRIEF not in token for token in command.argv)
    assert BRIEF not in repr(command) and "stdin" not in repr(command)
    for token in command.argv[1:]:
        assert token != "-m" and "=" not in token
        assert not any(word in token for word in _FORBIDDEN_WORDS)
    assert _remote_refs(spec) == refs_before
    assert not marker.exists()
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


def _assert_refused(call: Callable[[], object], marker: Path, git_calls: list[list[str]]) -> None:
    with pytest.raises(LaunchFailed) as info:
        call()
    message = str(info.value)
    assert message.startswith("grok-send-") and len(message) <= 80 and _TRIAL_CODE.fullmatch(message)
    assert BRIEF not in message and info.value.__cause__ is None and info.value.__context__ is None
    assert not marker.exists()
    assert all(call[0] == "git" and "push" not in call for call in git_calls)


@pytest.mark.parametrize("case", sorted(_DRIFT))
def test_send_refuses_drifted_checkout(
    case: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: tuple[str, Path],
    tmp_path: Path,
    git_calls: list[list[str]],
) -> None:
    binary, marker = fake_cli
    launch_plan = _plan(git_fixture, profile_fixture)
    _DRIFT[case](git_fixture, tmp_path)
    _assert_refused(lambda: build_send(launch_plan, GrokCliSendConfig(binary), now=NOW), marker, git_calls)


@pytest.mark.parametrize("case", sorted(_INVALID))
def test_send_refuses_invalid_plan(
    case: str,
    git_fixture: CheckoutSpec,
    profile_fixture: ChildProfile,
    fake_cli: tuple[str, Path],
    git_calls: list[list[str]],
) -> None:
    binary, marker = fake_cli
    launch_plan = _plan(git_fixture, profile_fixture)
    git_calls.clear()
    candidate, config_kind, now = _INVALID[case](launch_plan)
    config: object = {
        None: GrokCliSendConfig(binary),
        "small": GrokCliSendConfig(binary, max_message_bytes=64),
        "not-config": {"cli_binary": binary},
    }[config_kind]
    _assert_refused(lambda: build_send(candidate, config, now=now), marker, git_calls)
    assert git_calls == []


def test_send_keeps_approved_git_config(
    git_fixture: CheckoutSpec, tmp_path: Path, fake_cli: tuple[str, Path]
) -> None:
    binary, _marker = fake_cli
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

    command = build_send(launch_plan, GrokCliSendConfig(binary), now=NOW)

    assert command.env == dict(launch_plan.env)
    assert command.env["GIT_CONFIG_GLOBAL"] == str(global_config.resolve())
    assert command.env["GIT_CONFIG_SYSTEM"] == str(system_config.resolve())
    assert "GIT_CONFIG_NOSYSTEM" not in command.env


@pytest.mark.parametrize(
    ("binary", "limit"),
    [
        pytest.param("bin/grok", 100, id="relative-binary"),
        pytest.param("/bin/grok\n", 100, id="multiline-binary"),
        pytest.param("/bin/gr\x00ok", 100, id="nul-binary"),
        pytest.param(None, 100, id="missing-binary"),
        pytest.param("/bin/grok", 0, id="zero-limit"),
        pytest.param("/bin/grok", True, id="bool-limit"),
    ],
)
def test_config_refuses_invalid_values(binary: object, limit: object) -> None:
    with pytest.raises(LaunchFailed, match=r"\Agrok-send-config\Z"):
        GrokCliSendConfig(binary, limit)  # type: ignore[arg-type]


def test_module_has_no_http_imports_and_is_unregistered() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    banned_modules = {"subprocess", "socket", "ssl", "urllib", "requests", "httpx", "aiohttp", "http"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            names = []
        for name in names:
            assert name.split(".")[0] not in banned_modules, name
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
            assert not node.attr.startswith(("exec", "spawn", "system", "popen", "fork")), node.attr
    assert "grok-cli" not in registered()
    assert "grok_cli_send" not in (ROOT / "lib/qa_runners/__init__.py").read_text(encoding="utf-8")
