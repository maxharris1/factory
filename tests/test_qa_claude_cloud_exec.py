from __future__ import annotations

import ast
import builtins
import io
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from lib.qa_runners import _claude_cloud_exec as mod

HELPER_PATH = Path(__file__).resolve().parents[1] / "lib" / "qa_runners" / "_claude_cloud_exec.py"
ISOLATED_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA",
    "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA",
    "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}

FORBIDDEN_ENV_VARS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_SECURESTORAGE_CONFIG_DIR",
)

WORKER_SECRET_VARS = (
    "GH_TOKEN",
    "LINEAR_API_KEY",
    "QA_S3_SECRET",
    "AWS_SECRET_ACCESS_KEY",
)


def _run_isolated(
    raw_input: str | dict[str, object],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
    no_site: bool = False,
) -> dict[str, object]:
    source = HELPER_PATH.read_text(encoding="utf-8")
    stdin_text = raw_input if isinstance(raw_input, str) else json.dumps(raw_input)
    argv = [ISOLATED_PYTHON, "-I", *(["-S"] if no_site else []), "-c", source]
    proc = subprocess.run(
        argv,
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected 1 JSON line, got {proc.stdout!r}"
    return json.loads(lines[0])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    fields = stat_text.rpartition(")")[2].split()
    return fields[:1] != ["Z"]


def _git(*args: object, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", *map(str, args)],
        cwd=cwd,
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _create_source_repo(root: Path, branch: str = "main") -> tuple[Path, str]:
    source = root / "source.git-work"
    _git("init", "-b", branch, source)
    (source / "README.md").write_text("initial\n", encoding="utf-8")
    _git("add", ".", cwd=source)
    _git("commit", "-m", "initial", cwd=source)
    return source, _git("rev-parse", branch, cwd=source)


def _write_fake_claude(bin_dir: Path, state_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "claude"
    script = f"""#!{ISOLATED_PYTHON}
import json, os, pathlib, signal, subprocess, sys, time

state = pathlib.Path({str(state_dir)!r})
calls_file = state / "calls.jsonl"
mode_file = state / "mode.json"
mode = json.loads(mode_file.read_text(encoding="utf-8")) if mode_file.exists() else {{}}

argv = sys.argv[1:]
record = {{
    "pid": os.getpid(),
    "pgid": os.getpgrp(),
    "argv": argv,
    "cwd": os.getcwd(),
    "isatty": [sys.stdin.isatty(), sys.stdout.isatty(), sys.stderr.isatty()],
    "env": dict(os.environ),
}}
with calls_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")

if argv == ["--version"]:
    if mode.get("version_fail"):
        sys.stderr.write(mode["version_fail"] + "\\n")
        sys.exit(int(mode.get("version_exit", 1)))
    sys.stdout.write(mode.get("version_out", "2.1.323 (Claude Code)\\n"))
    if mode.get("version_err"):
        sys.stderr.write(mode["version_err"])
    sys.exit(0)

if "-p" in argv and "--cloud" in argv:
    if mode.get("stop_fail"):
        sys.stdout.write(mode.get("stop_stdout", ""))
        sys.stderr.write(mode["stop_fail"] + "\\n")
        sys.exit(int(mode.get("stop_exit", 1)))
    sys.stdout.write(mode.get("stop_stdout", '{{"ok": true}}\\n'))
    sys.exit(0)

if mode.get("spawn_grandchild"):
    ignore_term = bool(mode.get("grandchild_ignore_sigterm"))
    gc_code = (
        "import signal, time; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
        + "time.sleep(60)"
    )
    child = subprocess.Popen([sys.executable, "-c", gc_code])
    (state / "pids.json").write_text(
        json.dumps({{"parent": os.getpid(), "grandchild": child.pid}}),
        encoding="utf-8",
    )

if mode.get("trust_prompt"):
    sys.stdout.write("\\x1b[1mQuick safety check\\x1b[0m: Is this a project you created?\\n")
    sys.stdout.write("1. Yes, I trust this folder\\n2. No, exit\\n")
    sys.stdout.flush()
    if mode.get("exit_after_prompt"):
        sys.exit(0)
    time.sleep(60)
    sys.exit(0)

if mode.get("sleep_seconds"):
    sys.stdout.write("starting session...\\n")
    sys.stdout.flush()
    time.sleep(float(mode["sleep_seconds"]))
    sys.exit(0)

if mode.get("launch_fail"):
    sys.stdout.write(mode["launch_fail"] + "\\n")
    sys.stdout.flush()
    sys.exit(int(mode.get("launch_exit", 1)))

sys.stdout.write(
    mode.get(
        "launch_out",
        "View: https://claude.ai/code/session_01ABC\\n"
        "Resume with: claude --teleport session_01ABC\\n",
    )
)
sys.stdout.flush()
sys.exit(0)
"""
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _write_fake_git(bin_dir: Path, state_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "git"
    script = f"""#!{ISOLATED_PYTHON}
import json, os, pathlib, sys

state = pathlib.Path({str(state_dir)!r})
calls_file = state / "git_calls.jsonl"
mode_file = state / "git_mode.json"
mode = json.loads(mode_file.read_text(encoding="utf-8")) if mode_file.exists() else {{}}

argv = sys.argv[1:]
sub = argv[0] if argv else ""
with calls_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": argv, "cwd": os.getcwd()}}) + "\\n")

if mode.get("sleep_sub") == sub:
    import time
    time.sleep(float(mode.get("sleep_seconds", 5)))
    sys.exit(0)

if mode.get("fail_sub") == sub:
    sys.stderr.write(mode.get("fail_stderr", "fatal: simulated git error\\n"))
    sys.exit(int(mode.get("fail_exit", 128)))

if sub == "clone":
    dest = pathlib.Path(argv[-1])
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "HEAD").write_text("ref: refs/heads/main\\n", encoding="utf-8")
    sys.exit(0)

if sub == "init":
    dest = pathlib.Path(argv[-1])
    (dest / ".git").mkdir(parents=True, exist_ok=True)
    sys.exit(0)

if sub == "rev-parse":
    if "HEAD" in argv:
        sys.exit(1)
    sys.stdout.write("1" * 40 + "\\n")
    sys.exit(0)

sys.exit(0)
"""
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _poisoned_env(home: Path) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "xterm-256color",
        "CLAUDE_CONFIG_DIR": "/should/be/dropped/ambient",
    }
    for key in FORBIDDEN_ENV_VARS:
        env[key] = f"secret-{key}"
    for key in WORKER_SECRET_VARS:
        env[key] = f"worker-{key}"
    return env


def test_stdlib_only_and_no_file_reference() -> None:
    source = HELPER_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    stdlib = sys.stdlib_module_names | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib, f"non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import forbidden in standalone helper"
            assert node.module is not None
            assert node.module.split(".")[0] in stdlib, f"non-stdlib import: {node.module}"
        elif isinstance(node, ast.Name):
            assert node.id != "__file__", "__file__ must not be referenced"


@pytest.mark.parametrize("raw", ["", "{not json", "[]", '"hello"', "42"])
def test_invalid_json_stdin_returns_invalid_request(raw: str) -> None:
    out = io.StringIO()
    rc = mod.main(io.StringIO(raw), out)
    assert rc == 0
    in_proc = json.loads(out.getvalue())
    assert in_proc["ok"] is False
    assert in_proc["kind"] == "invalid_request"

    isolated = _run_isolated(raw)
    assert isolated["ok"] is False
    assert isolated["kind"] == "invalid_request"


def test_unknown_op_and_invalid_request_fields(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    res = _run_isolated({"op": "explode"}, env=_poisoned_env(home))
    assert res["ok"] is False
    assert res["kind"] == "invalid_request"

    bad_requests = [
        {"op": "version", "timeout": 0},
        {"op": "version", "timeout": True},
        {"op": "version", "config_dir": "bad\x00path"},
        {"op": "version", "config_dir": "bad\npath"},
        {"op": "stop", "agent_id": "../escape"},
        {
            "op": "launch",
            "repo": "../escape",
            "base_ref": "main",
            "remote_url": "https://github.com/org/repo.git",
            "brief": "run qa",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-1",
        },
        {
            "op": "launch",
            "repo": "org/repo",
            "base_ref": "-bad-ref",
            "remote_url": "https://github.com/org/repo.git",
            "brief": "run qa",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-1",
        },
        {
            "op": "launch",
            "repo": "org/repo",
            "base_ref": "main",
            "remote_url": "-u/tmp/evil",
            "brief": "run qa",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-1",
        },
    ]
    for req in bad_requests:
        resp = mod.dispatch(req, environ=_poisoned_env(home), home=home)
        assert resp["ok"] is False, req
        assert resp["kind"] == "invalid_request", req


def test_version_via_isolated_python_and_env_allowlist(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    cfg = str(tmp_path / "claude-profile")

    resp = _run_isolated(
        {
            "op": "version",
            "claude_binary": str(fake_claude),
            "config_dir": cfg,
            "timeout": 10,
        },
        env=_poisoned_env(home),
    )
    assert resp["ok"] is True
    assert resp["returncode"] == 0
    assert resp["version"] == "2.1.323"
    assert "2.1.323" in str(resp["stdout"])

    calls = [json.loads(line) for line in (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    seen_env = calls[0]["env"]
    assert seen_env["CLAUDE_CONFIG_DIR"] == cfg
    assert seen_env["LC_ALL"] == "C.UTF-8"
    for forbidden in (*FORBIDDEN_ENV_VARS, *WORKER_SECRET_VARS):
        assert forbidden not in seen_env


def test_version_error_and_not_found(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    (state / "mode.json").write_text(
        json.dumps(
            {
                "version_fail": "auth failed with sk-ant-secret999 at https://api.example.invalid/v1?token=abc",
                "version_exit": 2,
            }
        ),
        encoding="utf-8",
    )

    fail = mod.dispatch(
        {"op": "version", "claude_binary": str(fake_claude), "config_dir": str(tmp_path / "cfg")},
        environ=_poisoned_env(home),
        home=home,
    )
    assert fail["ok"] is False
    assert fail["kind"] == "cli_error"
    assert fail["returncode"] == 2
    assert "sk-ant-secret999" not in str(fail["error"])
    assert "https://api.example.invalid" not in str(fail["error"])

    missing = mod.dispatch(
        {"op": "version", "claude_binary": str(tmp_path / "no-such-claude")},
        environ=_poisoned_env(home),
        home=home,
    )
    assert missing["ok"] is False
    assert missing["kind"] == "not_found"


def test_launch_with_fake_git_and_fake_claude_via_isolated_python(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)
    work_root = tmp_path / "work"
    repo_cache = tmp_path / "cache"
    cfg = str(tmp_path / "claude-profile")
    brief = "SECRET_BRIEF_MARKER upload to https://upload.example.invalid/put?sig=signed123"

    resp = _run_isolated(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": brief,
            "work_root": str(work_root),
            "repo_cache": str(repo_cache),
            "lane_id": "lane-42",
            "accounts": [{"config_dir": cfg, "cli_environment": "ccpool_prod"}],
            "model": "claude-opus-4-6",
            "claude_binary": str(fake_claude),
            "git_binary": str(fake_git),
            "timeout": 20,
            "git_timeout": 20,
        },
        env=_poisoned_env(home),
    )

    expected_checkout = (work_root / "checkouts" / "acme__widget" / "main").resolve()
    assert resp["ok"] is True
    assert resp["returncode"] == 0
    assert resp["checkout"] == str(expected_checkout)
    assert "session_01ABC" in str(resp["output"])

    claude_calls = [json.loads(line) for line in (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(claude_calls) == 1
    call = claude_calls[0]
    assert call["isatty"] == [True, True, True]
    assert Path(call["cwd"]).resolve() == expected_checkout
    assert call["argv"] == ["--environment", "ccpool_prod", "--model", "claude-opus-4-6", "--cloud", brief]
    assert call["env"]["CLAUDE_CONFIG_DIR"] == cfg
    for forbidden in (*FORBIDDEN_ENV_VARS, *WORKER_SECRET_VARS):
        assert forbidden not in call["env"]

    git_calls = [json.loads(line) for line in (state / "git_calls.jsonl").read_text(encoding="utf-8").splitlines()]
    git_subs = [entry["argv"][0] for entry in git_calls]
    assert "clone" in git_subs
    assert "fetch" in git_subs
    assert "checkout" in git_subs
    assert "clean" in git_subs
    assert "update-ref" in git_subs

    for root in (work_root, repo_cache):
        for path in root.rglob("*"):
            if path.is_file():
                body = path.read_text(encoding="utf-8", errors="ignore")
                assert "SECRET_BRIEF_MARKER" not in body, f"brief leaked into {path}"
                assert "upload.example.invalid" not in body, f"upload link leaked into {path}"
                assert "signed123" not in body, f"upload sig leaked into {path}"


def test_launch_real_git_clean_checkout_recovery_and_advancing_tip(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    source, first_sha = _create_source_repo(tmp_path)
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    work_root = tmp_path / "work"
    repo_cache = tmp_path / "cache"
    cfg = str(tmp_path / "claude-profile")
    brief = "REAL_GIT_BRIEF_SECRET https://upload.example.invalid/lane?up=secret99"

    req = {
        "op": "launch",
        "repo": "acme/app",
        "base_ref": "main",
        "remote_url": str(source),
        "brief": brief,
        "work_root": str(work_root),
        "repo_cache": str(repo_cache),
        "lane_id": "lane-real-1",
        "accounts": [{"config_dir": cfg}],
        "claude_binary": str(fake_claude),
    }

    first = mod.dispatch(req, environ=_poisoned_env(home), home=home)
    assert first["ok"] is True
    checkout = Path(str(first["checkout"]))
    assert _git("rev-parse", "HEAD", cwd=checkout) == first_sha
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == "main"

    (checkout / "README.md").write_text("dirty tracked edit\n", encoding="utf-8")
    (checkout / "untracked.txt").write_text("stray\n", encoding="utf-8")
    nested = checkout / "nested-repo"
    _git("init", "-b", "main", nested)
    (nested / "junk.txt").write_text("nested\n", encoding="utf-8")

    (source / "README.md").write_text("updated upstream\n", encoding="utf-8")
    _git("add", ".", cwd=source)
    _git("commit", "-m", "second", cwd=source)
    second_sha = _git("rev-parse", "main", cwd=source)

    second = mod.dispatch({**req, "lane_id": "lane-real-2"}, environ=_poisoned_env(home), home=home)
    assert second["ok"] is True
    assert _git("rev-parse", "HEAD", cwd=checkout) == second_sha
    assert _git("status", "--porcelain", "--untracked-files=all", cwd=checkout) == ""
    assert not (checkout / "untracked.txt").exists()
    assert not nested.exists()
    assert (checkout / "README.md").read_text(encoding="utf-8") == "updated upstream\n"

    assert _git("for-each-ref", "--format=%(refname) %(objecttype) %(objectname)", "refs/tags", cwd=checkout) == (
        f"{mod.repository_binding_tag('ACME/App')} commit {second_sha}"
    )

    bare = repo_cache / "acme__app.git"
    assert _git("for-each-ref", "refs/factory-qa/", cwd=bare) == ""

    for root in (work_root, repo_cache):
        for path in root.rglob("*"):
            if path.is_file():
                body = path.read_text(encoding="utf-8", errors="ignore")
                assert "REAL_GIT_BRIEF_SECRET" not in body
                assert "upload.example.invalid" not in body


def test_launch_real_git_sha_detached_fallback_and_symlink_healing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    source, commit_sha = _create_source_repo(tmp_path)
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    work_root = tmp_path / "work"
    repo_cache = tmp_path / "cache"

    decoy = tmp_path / "decoy-repo"
    _git("init", "-b", "main", decoy)
    (decoy / "keep.txt").write_text("untouched\n", encoding="utf-8")
    checkout_slot = work_root / "checkouts" / "acme__app" / commit_sha
    checkout_slot.parent.mkdir(parents=True, exist_ok=True)
    checkout_slot.symlink_to(decoy)

    resp = mod.dispatch(
        {
            "op": "launch",
            "repo": "acme/app",
            "base_ref": commit_sha,
            "remote_url": str(source),
            "brief": "sha test",
            "work_root": str(work_root),
            "repo_cache": str(repo_cache),
            "lane_id": "lane-sha",
            "accounts": [{"config_dir": str(tmp_path / "cfg")}],
            "claude_binary": str(fake_claude),
        },
        environ=_poisoned_env(home),
        home=home,
    )
    assert resp["ok"] is True
    assert not checkout_slot.is_symlink()
    assert _git("rev-parse", "HEAD", cwd=checkout_slot) == commit_sha
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout_slot) == "HEAD"
    assert (decoy / "keep.txt").read_text(encoding="utf-8") == "untouched\n"


@pytest.mark.parametrize("ignore_sigterm", [False, True])
def test_launch_trust_prompt_aborts_and_kills_process_group(tmp_path: Path, ignore_sigterm: bool) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)
    (state / "mode.json").write_text(
        json.dumps(
            {
                "trust_prompt": True,
                "spawn_grandchild": True,
                "grandchild_ignore_sigterm": ignore_sigterm,
                "exit_after_prompt": ignore_sigterm,
            }
        ),
        encoding="utf-8",
    )

    resp = _run_isolated(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "run qa",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-trust",
            "accounts": [{"config_dir": str(tmp_path / "cfg")}],
            "claude_binary": str(fake_claude),
            "git_binary": str(fake_git),
            "timeout": 20,
        },
        env=_poisoned_env(home),
        timeout=15.0,
    )
    assert resp["ok"] is False
    assert resp["kind"] == "trust_prompt"
    assert "Quick safety check" in str(resp["output"])
    assert resp["checkout"]

    pids = json.loads((state / "pids.json").read_text(encoding="utf-8"))
    assert not _pid_alive(pids["parent"])
    assert not _pid_alive(pids["grandchild"])


def test_launch_timeout_kills_process_group(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)
    (state / "mode.json").write_text(
        json.dumps(
            {
                "spawn_grandchild": True,
                "sleep_seconds": 60,
            }
        ),
        encoding="utf-8",
    )

    resp = _run_isolated(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "run qa",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-timeout",
            "accounts": [{"config_dir": str(tmp_path / "cfg")}],
            "claude_binary": str(fake_claude),
            "git_binary": str(fake_git),
            "timeout": 0.4,
        },
        env=_poisoned_env(home),
        timeout=15.0,
    )
    assert resp["ok"] is False
    assert resp["kind"] == "timeout"
    assert resp["checkout"]

    pids = json.loads((state / "pids.json").read_text(encoding="utf-8"))
    assert not _pid_alive(pids["parent"])
    assert not _pid_alive(pids["grandchild"])


@pytest.mark.parametrize("field_name", ["work_root", "repo_cache"])
@pytest.mark.parametrize(
    "case",
    [
        "home_state_exact",
        "home_state_sub",
        "home_state_tilde",
        "home_config_exact",
        "home_config_sub",
        "home_ssh_exact",
        "home_ssh_tilde",
        "etc_factory_exact",
        "etc_factory_sub",
        "etc_dashboard_exact",
        "etc_dashboard_sub",
        "ancestor_home",
        "ancestor_tilde",
        "ancestor_etc",
        "symlink_to_ssh",
    ],
)
def test_protected_host_paths_rejected(tmp_path: Path, field_name: str, case: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    symlink = tmp_path / "sneaky-link"
    symlink.symlink_to(home / ".ssh")

    cases = {
        "home_state_exact": str(home / ".local" / "state" / "factory"),
        "home_state_sub": str(home / ".local" / "state" / "factory" / "work"),
        "home_state_tilde": "~/.local/state/factory/sub",
        "home_config_exact": str(home / ".config" / "factory"),
        "home_config_sub": str(home / ".config" / "factory" / "sub"),
        "home_ssh_exact": str(home / ".ssh"),
        "home_ssh_tilde": "~/.ssh",
        "etc_factory_exact": "/etc/factory",
        "etc_factory_sub": "/etc/factory/work",
        "etc_dashboard_exact": "/etc/factory-dashboard",
        "etc_dashboard_sub": "/etc/factory-dashboard/sub",
        "ancestor_home": str(home),
        "ancestor_tilde": "~",
        "ancestor_etc": "/etc",
        "symlink_to_ssh": str(symlink),
    }

    req = {
        "op": "launch",
        "repo": "acme/widget",
        "base_ref": "main",
        "remote_url": "https://github.com/acme/widget.git",
        "brief": "run qa",
        "work_root": str(tmp_path / "safe-work"),
        "repo_cache": str(tmp_path / "safe-cache"),
        "lane_id": "lane-protect",
        "accounts": [{"config_dir": str(tmp_path / "cfg")}],
    }
    req[field_name] = cases[case]

    resp = mod.dispatch(req, environ=_poisoned_env(home), home=home)
    assert resp["ok"] is False
    assert resp["kind"] == "protected_path"


def test_remote_url_rejects_protected_local_and_credentials(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    base_req = {
        "op": "launch",
        "repo": "acme/widget",
        "base_ref": "main",
        "brief": "run qa",
        "work_root": str(tmp_path / "work"),
        "repo_cache": str(tmp_path / "cache"),
        "lane_id": "lane-url",
        "accounts": [{"config_dir": str(tmp_path / "cfg")}],
    }

    for protected_url in (
        "file:///etc/factory/repo.git",
        "file:///etc/factory-dashboard/repo.git",
        str(home / ".ssh" / "repo"),
        "~/.local/state/factory/repo",
    ):
        resp = mod.dispatch({**base_req, "remote_url": protected_url}, environ=_poisoned_env(home), home=home)
        assert resp["ok"] is False
        assert resp["kind"] == "protected_path"

    for cred_url in (
        "https://user:supersecret@github.com/acme/widget.git",
        "https://ghp_secret_token@github.com/acme/widget.git",
        "ssh://git:supersecret@github.com/acme/widget.git",
        "git:supersecret@github.com:acme/widget.git",
    ):
        resp = mod.dispatch({**base_req, "remote_url": cred_url}, environ=_poisoned_env(home), home=home)
        assert resp["ok"] is False
        assert resp["kind"] == "invalid_request"
        assert "supersecret" not in str(resp["error"])
        assert "ghp_secret_token" not in str(resp["error"])


def test_stop_via_isolated_python_checkout_and_error_propagation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    checkout = tmp_path / "work" / "checkout"
    checkout.mkdir(parents=True)
    cfg = str(tmp_path / "claude-profile")

    resp = _run_isolated(
        {
            "op": "stop",
            "agent_id": "session_01XYZ",
            "claude_binary": str(fake_claude),
            "config_dir": cfg,
            "checkout": str(checkout),
            "timeout": 15,
        },
        env=_poisoned_env(home),
    )
    assert resp["ok"] is True
    assert resp["returncode"] == 0
    assert json.loads(str(resp["stdout"])) == {"ok": True}

    calls = [json.loads(line) for line in (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    assert calls[0]["argv"] == ["-p", "stop", "--cloud", "session_01XYZ", "--output-format", "json"]
    assert Path(calls[0]["cwd"]).resolve() == checkout.resolve()
    assert calls[0]["env"]["CLAUDE_CONFIG_DIR"] == cfg
    for forbidden in (*FORBIDDEN_ENV_VARS, *WORKER_SECRET_VARS):
        assert forbidden not in calls[0]["env"]

    protected_stop = mod.dispatch(
        {
            "op": "stop",
            "agent_id": "session_01XYZ",
            "claude_binary": str(fake_claude),
            "checkout": "~/.ssh",
        },
        environ=_poisoned_env(home),
        home=home,
    )
    assert protected_stop["ok"] is False
    assert protected_stop["kind"] == "protected_path"

    (state / "mode.json").write_text(
        json.dumps(
            {
                "stop_fail": "session stop failed Bearer secret_tok https://api.example.invalid/stop",
                "stop_stdout": '{"ok": false}\n',
                "stop_exit": 3,
            }
        ),
        encoding="utf-8",
    )
    failed = mod.dispatch(
        {
            "op": "stop",
            "agent_id": "session_01XYZ",
            "claude_binary": str(fake_claude),
            "config_dir": cfg,
            "checkout": str(tmp_path / "gone-checkout"),
        },
        environ=_poisoned_env(home),
        home=home,
    )
    assert failed["ok"] is False
    assert failed["kind"] == "cli_error"
    assert failed["returncode"] == 3
    assert failed["stdout"] == '{"ok": false}\n'
    assert "session stop failed" in str(failed["stderr"])
    assert "secret_tok" not in str(failed["error"])
    assert "https://api.example.invalid" not in str(failed["error"])


def test_config_dir_unreadable_and_nonexistent_succeeds(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)

    locked = tmp_path / "locked-config"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        for cfg_path in (str(locked), str(locked / "nonexistent" / "profile")):
            ver = _run_isolated(
                {"op": "version", "claude_binary": str(fake_claude), "config_dir": cfg_path},
                env=_poisoned_env(home),
            )
            assert ver["ok"] is True

            launched = _run_isolated(
                {
                    "op": "launch",
                    "repo": "acme/widget",
                    "base_ref": "main",
                    "remote_url": "https://github.com/acme/widget.git",
                    "brief": "check unreadable config dir",
                    "work_root": str(tmp_path / "work"),
                    "repo_cache": str(tmp_path / "cache"),
                    "lane_id": f"lane-{os.path.basename(cfg_path)}",
                    "accounts": [{"config_dir": cfg_path}],
                    "claude_binary": str(fake_claude),
                    "git_binary": str(fake_git),
                },
                env=_poisoned_env(home),
            )
            assert launched["ok"] is True

            stopped = _run_isolated(
                {
                    "op": "stop",
                    "agent_id": "session_01ABC",
                    "claude_binary": str(fake_claude),
                    "config_dir": cfg_path,
                },
                env=_poisoned_env(home),
            )
            assert stopped["ok"] is True

        calls = [json.loads(line) for line in (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(calls) == 6
        expected_configs = [
            str(locked),
            str(locked),
            str(locked),
            str(locked / "nonexistent" / "profile"),
            str(locked / "nonexistent" / "profile"),
            str(locked / "nonexistent" / "profile"),
        ]
        assert [c["env"]["CLAUDE_CONFIG_DIR"] for c in calls] == expected_configs
        for call in calls:
            for forbidden in FORBIDDEN_ENV_VARS:
                assert forbidden not in call["env"]
    finally:
        locked.chmod(stat.S_IRWXU)


def test_config_dir_never_statted_opened_or_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)
    sentinel_dir = str(tmp_path / "untouchable-claude-config")
    touched: list[tuple[str, str]] = []

    def _matched_path(arg: object) -> str | None:
        if isinstance(arg, (str, bytes, os.PathLike)):
            text = os.fsdecode(arg)
            if text == sentinel_dir or text.startswith(sentinel_dir + os.sep):
                return text
        return None

    for target, attr in (
        (os, "stat"),
        (os, "lstat"),
        (os, "open"),
        (os, "listdir"),
        (os, "scandir"),
        (builtins, "open"),
    ):
        orig: Callable[..., object] = getattr(target, attr)
        label = f"{target.__name__}.{attr}"

        def _make_spy(fn: Callable[..., object], name: str) -> Callable[..., object]:
            def _spy(*args: object, **kwargs: object) -> object:
                candidate = args[0] if args else kwargs.get("path", kwargs.get("file"))
                hit = _matched_path(candidate)
                if hit is not None:
                    touched.append((name, hit))
                return fn(*args, **kwargs)

            return _spy

        monkeypatch.setattr(target, attr, _make_spy(orig, label))

    env = _poisoned_env(home)
    assert mod.dispatch(
        {"op": "version", "claude_binary": str(fake_claude), "config_dir": sentinel_dir},
        environ=env,
        home=home,
    )["ok"] is True
    assert mod.dispatch(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "spy test",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-spy",
            "accounts": [{"config_dir": sentinel_dir}],
            "claude_binary": str(fake_claude),
            "git_binary": str(fake_git),
        },
        environ=env,
        home=home,
    )["ok"] is True
    assert mod.dispatch(
        {
            "op": "stop",
            "agent_id": "session_01ABC",
            "claude_binary": str(fake_claude),
            "config_dir": sentinel_dir,
        },
        environ=env,
        home=home,
    )["ok"] is True

    assert touched == [], f"config_dir was touched on disk: {touched}"


def test_git_and_launch_error_kinds_and_sanitization(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)
    env = _poisoned_env(home)

    base_req = {
        "op": "launch",
        "repo": "acme/widget",
        "base_ref": "main",
        "remote_url": "https://github.com/acme/widget.git",
        "brief": "run qa",
        "work_root": str(tmp_path / "work"),
        "repo_cache": str(tmp_path / "cache"),
        "lane_id": "lane-err",
        "claude_binary": str(fake_claude),
        "git_binary": str(fake_git),
    }

    missing_git = mod.dispatch(
        {**base_req, "git_binary": str(tmp_path / "no-such-git")},
        environ=env,
        home=home,
    )
    assert missing_git["ok"] is False
    assert missing_git["kind"] == "git_not_found"
    assert missing_git["subcommand"] == "clone"

    (state / "git_mode.json").write_text(
        json.dumps(
            {
                "fail_sub": "clone",
                "fail_stderr": "fatal: unable to access https://secret.example.invalid/r?token=tok123\n",
                "fail_exit": 128,
            }
        ),
        encoding="utf-8",
    )
    git_err = mod.dispatch(base_req, environ=env, home=home)
    assert git_err["ok"] is False
    assert git_err["kind"] == "git_error"
    assert git_err["subcommand"] == "clone"
    assert git_err["returncode"] == 128
    assert "secret.example.invalid" not in str(git_err["error"])
    assert "tok123" not in str(git_err["error"])

    (state / "git_mode.json").write_text(
        json.dumps({"sleep_sub": "clone", "sleep_seconds": 5}),
        encoding="utf-8",
    )
    git_to = mod.dispatch({**base_req, "git_timeout": 0.2}, environ=env, home=home)
    assert git_to["ok"] is False
    assert git_to["kind"] == "git_timeout"
    assert git_to["subcommand"] == "clone"

    (state / "git_mode.json").unlink()
    (state / "mode.json").write_text(
        json.dumps({"launch_fail": "boom Bearer tok999 https://upload.example.invalid/x", "launch_exit": 4}),
        encoding="utf-8",
    )
    cli_err = mod.dispatch(base_req, environ=env, home=home)
    assert cli_err["ok"] is False
    assert cli_err["kind"] == "cli_error"
    assert cli_err["returncode"] == 4
    assert cli_err["checkout"]
    assert "tok999" not in str(cli_err["error"])
    assert "upload.example.invalid" not in str(cli_err["error"])

    calls = [json.loads(line) for line in (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "CLAUDE_CONFIG_DIR" not in calls[-1]["env"]
    for forbidden in (*FORBIDDEN_ENV_VARS, *WORKER_SECRET_VARS):
        assert forbidden not in calls[-1]["env"]

    missing_claude = mod.dispatch(
        {**base_req, "claude_binary": str(tmp_path / "no-such-claude")},
        environ=env,
        home=home,
    )
    assert missing_claude["ok"] is False
    assert missing_claude["kind"] == "not_found"
    assert missing_claude["checkout"]


def test_incomplete_bare_cache_is_healed_and_cleanup_error_does_not_mask_primary_error(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    source, sha = _create_source_repo(tmp_path)
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    work_root = tmp_path / "work"
    repo_cache = tmp_path / "cache"
    broken_bare = repo_cache / "acme__app.git"
    broken_bare.mkdir(parents=True)

    healed = mod.dispatch(
        {
            "op": "launch",
            "repo": "acme/app",
            "base_ref": "main",
            "remote_url": str(source),
            "brief": "heal bare cache",
            "work_root": str(work_root),
            "repo_cache": str(repo_cache),
            "lane_id": "lane-heal",
            "claude_binary": str(fake_claude),
        },
        environ=_poisoned_env(home),
        home=home,
    )
    assert healed["ok"] is True
    assert _git("rev-parse", "HEAD", cwd=Path(str(healed["checkout"]))) == sha

    fake_git = _write_fake_git(tmp_path / "bin2", state)
    (state / "git_mode.json").write_text(
        json.dumps(
            {
                "fail_sub": "rev-parse",
                "fail_stderr": "fatal: primary rev-parse failure\n",
                "fail_exit": 128,
                "sleep_sub": "update-ref",
                "sleep_seconds": 5,
            }
        ),
        encoding="utf-8",
    )
    err = mod.dispatch(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "primary error preserved",
            "work_root": str(tmp_path / "work2"),
            "repo_cache": str(tmp_path / "cache2"),
            "lane_id": "lane-mask",
            "claude_binary": str(fake_claude),
            "git_binary": str(fake_git),
            "git_timeout": 0.25,
        },
        environ=_poisoned_env(home),
        home=home,
    )
    assert err["ok"] is False
    assert err["kind"] == "git_error"
    assert err["subcommand"] == "rev-parse"


def test_operational_filesystem_failures_return_structured_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    fake_git = _write_fake_git(tmp_path / "bin", state)
    env = _poisoned_env(home)

    base_launch = {
        "op": "launch",
        "repo": "acme/widget",
        "base_ref": "main",
        "remote_url": "https://github.com/acme/widget.git",
        "brief": "fs failure test",
        "work_root": str(tmp_path / "work"),
        "repo_cache": str(tmp_path / "cache"),
        "lane_id": "lane-fs",
        "claude_binary": str(fake_claude),
        "git_binary": str(fake_git),
    }

    work_file = tmp_path / "work-is-file"
    work_file.write_text("not a dir\n", encoding="utf-8")
    resp_work_file = _run_isolated({**base_launch, "work_root": str(work_file)}, env=env)
    assert resp_work_file["ok"] is False
    assert resp_work_file["kind"] == "os_error"

    cache_file = tmp_path / "cache-is-file"
    cache_file.write_text("not a dir\n", encoding="utf-8")
    resp_cache_file = _run_isolated({**base_launch, "repo_cache": str(cache_file)}, env=env)
    assert resp_cache_file["ok"] is False
    assert resp_cache_file["kind"] == "os_error"

    loop_a = tmp_path / "loop-a"
    loop_b = tmp_path / "loop-b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    resp_loop = _run_isolated({**base_launch, "work_root": str(loop_a)}, env=env)
    assert resp_loop["ok"] is False
    assert resp_loop["kind"] == "os_error"

    readonly_work = tmp_path / "readonly-work"
    readonly_work.mkdir()
    readonly_work.chmod(0o500)
    unreadable_stop_parent = tmp_path / "unreadable-stop"
    unreadable_stop_parent.mkdir()
    unreadable_stop_parent.chmod(0o000)
    try:
        resp_ro = _run_isolated({**base_launch, "work_root": str(readonly_work)}, env=env)
        assert resp_ro["ok"] is False
        assert resp_ro["kind"] == "os_error"

        resp_stop_unreadable = _run_isolated(
            {
                "op": "stop",
                "agent_id": "session_01XYZ",
                "claude_binary": str(fake_claude),
                "checkout": str(unreadable_stop_parent / "checkout"),
            },
            env=env,
        )
        assert resp_stop_unreadable["ok"] is False
        assert resp_stop_unreadable["kind"] == "os_error"
    finally:
        readonly_work.chmod(stat.S_IRWXU)
        unreadable_stop_parent.chmod(stat.S_IRWXU)

    source = HELPER_PATH.read_text(encoding="utf-8")
    raw_proc = subprocess.run(
        [ISOLATED_PYTHON, "-I", "-c", source],
        input=b"\xff\xfe\xfd",
        capture_output=True,
        env=env,
        timeout=30.0,
        check=False,
    )
    assert raw_proc.returncode == 0, f"stderr={raw_proc.stderr!r} stdout={raw_proc.stdout!r}"
    raw_resp = json.loads(raw_proc.stdout.decode("utf-8").strip())
    assert raw_resp["ok"] is False
    assert raw_resp["kind"] == "invalid_request"


def test_non_utf8_child_output_returns_structured_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {**_poisoned_env(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}

    bin_dir = tmp_path / "raw-bin"
    bin_dir.mkdir()
    bad_claude = bin_dir / "claude-latin1"
    bad_claude.write_text(
        f"#!{ISOLATED_PYTHON}\n"
        "import sys\n"
        "sys.stderr.buffer.write(b'error opening caf\\xe9.txt\\n')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    bad_claude.chmod(0o755)

    ver_err = _run_isolated({"op": "version", "claude_binary": str(bad_claude)}, env=env)
    assert ver_err["ok"] is False
    assert ver_err["kind"] == "cli_error"
    assert ver_err["returncode"] == 1
    assert "\ufffd" in str(ver_err["stderr"])

    stop_err = _run_isolated(
        {"op": "stop", "agent_id": "session_01XYZ", "claude_binary": str(bad_claude)},
        env=env,
    )
    assert stop_err["ok"] is False
    assert stop_err["kind"] == "cli_error"
    assert stop_err["returncode"] == 1
    assert "\ufffd" in str(stop_err["stderr"])

    bad_git = bin_dir / "git-latin1"
    bad_git.write_text(
        f"#!{ISOLATED_PYTHON}\n"
        "import sys\n"
        "sys.stderr.buffer.write(b'fatal: bad path caf\\xe9.txt\\n')\n"
        "sys.exit(128)\n",
        encoding="utf-8",
    )
    bad_git.chmod(0o755)

    git_err = _run_isolated(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "latin1 git",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-latin1",
            "claude_binary": str(bad_claude),
            "git_binary": str(bad_git),
        },
        env=env,
    )
    assert git_err["ok"] is False
    assert git_err["kind"] == "git_error"
    assert git_err["returncode"] == 128
    assert "\ufffd" in str(git_err["stderr"])

    ok_claude = bin_dir / "claude-latin1-ok"
    ok_claude.write_text(
        f"#!{ISOLATED_PYTHON}\n"
        "import sys\n"
        "sys.stdout.buffer.write(b'2.1.323 caf\\xe9\\n')\n"
        "sys.stderr.buffer.write(b'warn caf\\xe9\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    ok_claude.chmod(0o755)
    ver_ok = _run_isolated({"op": "version", "claude_binary": str(ok_claude)}, env=env)
    assert ver_ok["ok"] is True
    assert ver_ok["version"] == "2.1.323"
    assert "\ufffd" in str(ver_ok["stdout"])


def test_launch_real_git_cleans_dirty_submodules_and_in_progress_git_state(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    env = _poisoned_env(home)

    inner = tmp_path / "inner-sub"
    _git("init", "-b", "main", inner)
    (inner / "inner.txt").write_text("inner-v1\n", encoding="utf-8")
    _git("add", ".", cwd=inner)
    _git("commit", "-m", "inner v1", cwd=inner)

    sub = tmp_path / "sub-repo"
    _git("init", "-b", "main", sub)
    (sub / "file").write_text("sub-v1\n", encoding="utf-8")
    _git("add", ".", cwd=sub)
    _git("commit", "-m", "sub v1", cwd=sub)
    _git("-c", "protocol.file.allow=always", "submodule", "add", str(inner), "nested", cwd=sub)
    _git("commit", "-m", "add nested submodule", cwd=sub)

    source, _ = _create_source_repo(tmp_path)
    _git("-c", "protocol.file.allow=always", "submodule", "add", str(sub), "lib/sub", cwd=source)
    _git("commit", "-m", "add lib/sub", cwd=source)
    base_sha = _git("rev-parse", "main", cwd=source)

    work_root = tmp_path / "work"
    repo_cache = tmp_path / "cache"
    req = {
        "op": "launch",
        "repo": "acme/subproj",
        "base_ref": "main",
        "remote_url": str(source),
        "brief": "submodule clean test",
        "work_root": str(work_root),
        "repo_cache": str(repo_cache),
        "lane_id": "lane-sub-1",
        "accounts": [{"config_dir": str(tmp_path / "cfg")}],
        "claude_binary": str(fake_claude),
    }

    first = mod.dispatch(req, environ=env, home=home)
    assert first["ok"] is True
    checkout = Path(str(first["checkout"]))
    assert _git("rev-parse", "HEAD", cwd=checkout) == base_sha

    _git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive", cwd=checkout)
    (checkout / "lib" / "sub" / "file").write_text("dirty tracked edit\n", encoding="utf-8")
    (checkout / "lib" / "sub" / "leftover").write_text("stray untracked\n", encoding="utf-8")
    (checkout / "lib" / "sub" / "nested" / "inner.txt").write_text("dirty nested\n", encoding="utf-8")
    (checkout / "lib" / "sub" / "nested" / "stray").write_text("nested stray\n", encoding="utf-8")
    ro_dir = checkout / "lib" / "sub" / "ro-dir"
    ro_dir.mkdir()
    (ro_dir / "locked.txt").write_text("locked\n", encoding="utf-8")
    ro_dir.chmod(0o500)
    rebase_dir = checkout / ".git" / "rebase-merge"
    rebase_dir.mkdir()
    (rebase_dir / "head-name").write_text("refs/heads/main\n", encoding="utf-8")

    try:
        second = mod.dispatch({**req, "lane_id": "lane-sub-2"}, environ=env, home=home)
    finally:
        if ro_dir.exists():
            ro_dir.chmod(stat.S_IRWXU)

    assert second["ok"] is True
    assert _git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none", cwd=checkout) == ""
    assert _git("-C", "lib/sub", "status", "--porcelain", cwd=checkout) == ""
    assert list((checkout / "lib" / "sub").iterdir()) == []
    assert not (checkout / ".git" / "modules").exists()
    assert not rebase_dir.exists()

    _git("init", "-b", "main", checkout / "lib" / "sub")
    (checkout / "lib" / "sub" / "manual.txt").write_text("manual repo\n", encoding="utf-8")

    decoy = tmp_path / "decoy-outside"
    decoy.mkdir()
    (decoy / "keep.txt").write_text("must survive\n", encoding="utf-8")

    (sub / "file").write_text("sub-v2\n", encoding="utf-8")
    _git("add", ".", cwd=sub)
    _git("commit", "-m", "sub v2", cwd=sub)
    _git("-c", "protocol.file.allow=always", "submodule", "update", "--remote", cwd=source)
    _git("add", "lib/sub", cwd=source)
    _git("commit", "-m", "bump submodule", cwd=source)
    bumped_sha = _git("rev-parse", "main", cwd=source)

    third = mod.dispatch({**req, "lane_id": "lane-sub-3"}, environ=env, home=home)
    assert third["ok"] is True
    assert _git("rev-parse", "HEAD", cwd=checkout) == bumped_sha
    assert _git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none", cwd=checkout) == ""
    assert list((checkout / "lib" / "sub").iterdir()) == []

    (checkout / "lib" / "sub").rmdir()
    (checkout / "lib" / "sub").symlink_to(decoy)
    fourth = mod.dispatch({**req, "lane_id": "lane-sub-4"}, environ=env, home=home)
    assert fourth["ok"] is True
    assert not (checkout / "lib" / "sub").is_symlink()
    assert (checkout / "lib" / "sub").is_dir()
    assert (decoy / "keep.txt").read_text(encoding="utf-8") == "must survive\n"

    _git("-c", "protocol.file.allow=always", "submodule", "update", "--init", cwd=checkout)
    assert (checkout / "lib" / "sub" / "file").read_text(encoding="utf-8") == "sub-v2\n"


def test_launch_real_git_cleans_non_utf8_submodule_and_index_flags(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    env = _poisoned_env(home)

    sub = tmp_path / "sub-latin1"
    _git("init", "-b", "main", sub)
    (sub / "file").write_text("sub-v1\n", encoding="utf-8")
    _git("add", ".", cwd=sub)
    _git("commit", "-m", "sub v1", cwd=sub)

    source, _ = _create_source_repo(tmp_path)
    (source / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (source / "notes.txt").write_text("clean notes\n", encoding="utf-8")
    _git("add", ".gitignore", "notes.txt", cwd=source)
    _git("commit", "-m", "add gitignore and notes", cwd=source)

    latin1_rel = b"lib/caf\xe9"
    add_proc = subprocess.run(
        [b"git", b"-c", b"protocol.file.allow=always", b"submodule", b"add", os.fsencode(sub), latin1_rel],
        cwd=os.fsencode(source),
        env=GIT_ENV,
        capture_output=True,
        check=False,
    )
    assert add_proc.returncode == 0, add_proc.stderr
    _git("commit", "-m", "add latin1 submodule", cwd=source)
    base_sha = _git("rev-parse", "main", cwd=source)

    req = {
        "op": "launch",
        "repo": "acme/latin1sub",
        "base_ref": "main",
        "remote_url": str(source),
        "brief": "latin1 submodule clean test",
        "work_root": str(tmp_path / "work"),
        "repo_cache": str(tmp_path / "cache"),
        "lane_id": "lane-latin1-1",
        "accounts": [{"config_dir": str(tmp_path / "cfg")}],
        "claude_binary": str(fake_claude),
    }

    first = mod.dispatch(req, environ=env, home=home)
    assert first["ok"] is True
    checkout = Path(str(first["checkout"]))
    checkout_bytes = os.fsencode(checkout)
    sub_bytes = os.path.join(checkout_bytes, latin1_rel)
    assert _git("rev-parse", "HEAD", cwd=checkout) == base_sha

    init_proc = subprocess.run(
        [b"git", b"-c", b"protocol.file.allow=always", b"submodule", b"update", b"--init"],
        cwd=checkout_bytes,
        env=GIT_ENV,
        capture_output=True,
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stderr
    with open(os.path.join(sub_bytes, b"file"), "wb") as fh:
        fh.write(b"dirty tracked edit\n")
    with open(os.path.join(sub_bytes, b"untracked.txt"), "wb") as fh:
        fh.write(b"dirty untracked\n")
    with open(os.path.join(sub_bytes, b"stray.ignored"), "wb") as fh:
        fh.write(b"dirty ignored\n")
    assert os.path.exists(os.path.join(sub_bytes, b".git"))

    _git("config", "--local", "status.showUntrackedFiles", "no", cwd=checkout)
    _git("config", "--local", "diff.ignoreSubmodules", "all", cwd=checkout)
    _git("update-index", "--skip-worktree", "README.md", cwd=checkout)
    _git("update-index", "--assume-unchanged", "notes.txt", cwd=checkout)
    (checkout / "README.md").write_text("dirty skip-worktree\n", encoding="utf-8")
    (checkout / "notes.txt").write_text("dirty assume-unchanged\n", encoding="utf-8")

    second = mod.dispatch({**req, "lane_id": "lane-latin1-2"}, environ=env, home=home)
    assert second["ok"] is True
    assert os.path.isdir(sub_bytes) and not os.path.islink(sub_bytes)
    assert os.listdir(sub_bytes) == []
    assert (checkout / "README.md").read_text(encoding="utf-8") == "initial\n"
    assert (checkout / "notes.txt").read_text(encoding="utf-8") == "clean notes\n"

    cfg_proc = subprocess.run(
        [b"git", b"config", b"--local", b"--name-only", b"--null", b"--get-regexp", b"^submodule\\."],
        cwd=checkout_bytes,
        env=GIT_ENV,
        capture_output=True,
        check=False,
    )
    assert cfg_proc.returncode == 1
    assert cfg_proc.stdout == b""

    status_proc = subprocess.run(
        [
            b"git",
            b"status",
            b"--porcelain=v1",
            b"-z",
            b"--untracked-files=all",
            b"--ignored=matching",
            b"--ignore-submodules=none",
        ],
        cwd=checkout_bytes,
        env=GIT_ENV,
        capture_output=True,
        check=False,
    )
    assert status_proc.returncode == 0
    assert status_proc.stdout == b""

    with open(os.path.join(sub_bytes, b"leftover.txt"), "wb") as fh:
        fh.write(b"uninit stray\n")
    with open(os.path.join(sub_bytes, b"leftover.ignored"), "wb") as fh:
        fh.write(b"uninit ignored\n")

    third = mod.dispatch({**req, "lane_id": "lane-latin1-3"}, environ=env, home=home)
    assert third["ok"] is True
    assert os.listdir(sub_bytes) == []


def test_launch_fails_closed_when_checkout_verification_detects_dirt(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    env = _poisoned_env(home)

    bin_dir = tmp_path / "dirty-git-bin"
    bin_dir.mkdir()
    dirty_git = bin_dir / "git"
    dirty_git.write_text(
        f"""#!{ISOLATED_PYTHON}
import json, os, pathlib, sys

state = pathlib.Path({str(state)!r})
mode_file = state / "dirty_git_mode.json"
mode = json.loads(mode_file.read_text(encoding="utf-8")) if mode_file.exists() else {{}}
argv = sys.argv[1:]
sub = argv[0] if argv else ""

if sub == "clone":
    dest = pathlib.Path(argv[-1])
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "HEAD").write_text("ref: refs/heads/main\\n", encoding="utf-8")
    sys.exit(0)

if sub == "init":
    dest = pathlib.Path(argv[-1])
    (dest / ".git").mkdir(parents=True, exist_ok=True)
    sys.exit(0)

if sub == "rev-parse":
    if "HEAD" in argv:
        sys.exit(1)
    if "HEAD^{{commit}}" in argv and mode.get("head_sha"):
        sys.stdout.write(mode["head_sha"] + "\\n")
        sys.exit(0)
    sys.stdout.write("1" * 40 + "\\n")
    sys.exit(0)

if sub == "ls-files":
    if mode.get("ls_files_exit"):
        sys.stderr.write("fatal: index corrupt\\n")
        sys.exit(int(mode["ls_files_exit"]))
    if mode.get("nonempty_gitlink"):
        sys.stdout.buffer.write(b"160000 " + b"2" * 40 + b" 0\\tlib/caf\\xe9\\x00")
        sys.exit(0)
    sys.exit(0)

if sub == "clean" and mode.get("plant_in_gitlink"):
    target = os.path.join(os.fsencode(os.getcwd()), b"lib/caf\\xe9")
    os.makedirs(target, exist_ok=True)
    with open(os.path.join(target, b"stuck.txt"), "wb") as fh:
        fh.write(b"cannot clean\\n")
    sys.exit(0)

if sub == "status" and mode.get("dirty_status"):
    sys.stdout.buffer.write(b" M lib/caf\\xe9\\x00")
    sys.exit(0)

sys.exit(0)
""",
        encoding="utf-8",
    )
    dirty_git.chmod(0o755)

    base_req = {
        "op": "launch",
        "repo": "acme/verify",
        "base_ref": "main",
        "remote_url": "https://github.com/acme/verify.git",
        "brief": "verify cleanliness",
        "work_root": str(tmp_path / "work"),
        "repo_cache": str(tmp_path / "cache"),
        "lane_id": "lane-verify",
        "claude_binary": str(fake_claude),
        "git_binary": str(dirty_git),
    }

    (state / "dirty_git_mode.json").write_text(json.dumps({"dirty_status": True}), encoding="utf-8")
    dirty_resp = mod.dispatch(base_req, environ=env, home=home)
    assert dirty_resp["ok"] is False
    assert dirty_resp["kind"] == "git_error"
    assert not (state / "calls.jsonl").exists()

    (state / "dirty_git_mode.json").write_text(
        json.dumps({"nonempty_gitlink": True, "plant_in_gitlink": True}),
        encoding="utf-8",
    )
    gitlink_resp = mod.dispatch(base_req, environ=env, home=home)
    assert gitlink_resp["ok"] is False
    assert gitlink_resp["kind"] == "git_error"
    assert not (state / "calls.jsonl").exists()

    (state / "dirty_git_mode.json").write_text(json.dumps({"ls_files_exit": 128}), encoding="utf-8")
    ls_resp = mod.dispatch(base_req, environ=env, home=home)
    assert ls_resp["ok"] is False
    assert ls_resp["kind"] == "git_error"
    assert not (state / "calls.jsonl").exists()

    (state / "dirty_git_mode.json").write_text(json.dumps({"head_sha": "2" * 40}), encoding="utf-8")
    sha_resp = mod.dispatch(base_req, environ=env, home=home)
    assert sha_resp["ok"] is False
    assert sha_resp["kind"] == "git_error"
    assert not (state / "calls.jsonl").exists()


def test_stop_unreadable_checkout_fails_even_when_is_dir_returns_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_claude = _write_fake_claude(tmp_path / "bin", state)
    unreadable_parent = tmp_path / "unreadable-stop-313"
    unreadable_parent.mkdir()
    unreadable_parent.chmod(0o000)

    monkeypatch.setattr(Path, "is_dir", lambda _self: False)
    try:
        resp = mod.dispatch(
            {
                "op": "stop",
                "agent_id": "session_01XYZ",
                "claude_binary": str(fake_claude),
                "checkout": str(unreadable_parent / "checkout"),
            },
            environ=_poisoned_env(home),
            home=home,
        )
    finally:
        unreadable_parent.chmod(stat.S_IRWXU)

    assert resp["ok"] is False
    assert resp["kind"] == "os_error"


def _warm_sha_cache(tmp_path: Path) -> tuple[Path, str, dict[str, object]]:
    home = tmp_path / "home"
    home.mkdir()
    source, commit_sha = _create_source_repo(tmp_path)
    request: dict[str, object] = {
        "op": "launch",
        "repo": "acme/app",
        "base_ref": commit_sha,
        "remote_url": str(source),
        "brief": "sha probe",
        "work_root": str(tmp_path / "work"),
        "repo_cache": str(tmp_path / "cache"),
        "lane_id": "lane-warm",
        "config_dir": str(tmp_path / "cfg"),
        "claude_binary": str(_write_fake_claude(tmp_path / "bin", tmp_path / "state")),
    }
    resp = mod.dispatch(request, environ=_poisoned_env(home), home=home)
    assert resp["ok"] is True, resp
    return home, commit_sha, request


def test_sha_branch_probe_http_404_never_falls_back_to_raw_sha(tmp_path: Path) -> None:
    import contextlib
    import socket
    import threading

    home, commit_sha, request = _warm_sha_cache(tmp_path)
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
                    except OSError:
                        break
                    if not chunk:
                        break
                    data += chunk
                if data:
                    requests.append(data)
                    status = "404 Not Found" if len(requests) == 1 else "503 Service Unavailable"
                    with contextlib.suppress(OSError):
                        conn.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode())

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        resp = mod.dispatch(
            {**request, "remote_url": f"http://127.0.0.1:{port}/acme/app.git", "lane_id": "lane-404"},
            environ={**_poisoned_env(home), "GIT_TERMINAL_PROMPT": "0"},
            home=home,
        )
    finally:
        stopping.set()
        listener.close()
        thread.join(timeout=2)
    assert resp["ok"] is False
    assert resp["kind"] == "git_error"
    assert "503" not in str(resp["stderr"]).replace(f"127.0.0.1:{port}", "")
    assert len(requests) == 1


@pytest.mark.parametrize(
    "stderr_msg",
    [
        "ERROR: Repository not found.\nfatal: Could not read from remote repository.",
        "fatal: repository 'ssh://git@repo.invalid/acme/app.git/' not found",
        "remote: GitLab: You are not allowed to download code from this project.\n"
        "fatal: Could not read from remote repository.",
        "remote: rate limit exceeded (429)\nfatal: Could not read from remote repository.",
        "fatal: protocol error: bad pack header",
        "remote: fatal: couldn't find remote ref refs/heads/{sha}\nfatal: Could not read from remote repository.",
    ],
    ids=["repo-not-found", "repository-location-not-found", "gitlab-denied", "ssh-429", "protocol-error", "spoofed-sideband"],
)
def test_sha_branch_probe_ssh_failure_other_than_missing_ref_never_falls_back(tmp_path: Path, stderr_msg: str) -> None:
    home, commit_sha, request = _warm_sha_cache(tmp_path)
    call_log = tmp_path / "ssh-calls.log"
    fake_ssh = tmp_path / "fake-ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{call_log}"\n'
        "cat <<'EOF' >&2\n"
        f"{stderr_msg.format(sha=commit_sha)}\n"
        "EOF\n"
        "exit 128\n",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)

    resp = mod.dispatch(
        {**request, "remote_url": "ssh://git@repo.invalid/acme/app.git", "lane_id": "lane-ssh"},
        environ={**_poisoned_env(home), "GIT_SSH_COMMAND": str(fake_ssh)},
        home=home,
    )
    assert resp["ok"] is False
    assert resp["kind"] == "git_error"
    upload_packs = [line for line in call_log.read_text(encoding="utf-8").splitlines() if "git-upload-pack" in line]
    assert len(upload_packs) == 1


@pytest.mark.parametrize(
    "text",
    [
        "fatal: repository 'https://github.com/acme/app.git/' not found",
        "fatal: repository 'ssh://git@repo.invalid/acme/app.git/' not found",
        "ERROR: Repository not found.",
        "fatal: unable to access 'https://x/': The requested URL returned error: 503",
        "fatal: couldn't find remote ref refs/heads/main",
    ],
)
def test_git_error_classifiers_match_claude_cloud(text: str) -> None:
    from lib.qa_runners import claude_cloud

    assert mod._is_access_denied(text) == claude_cloud._is_access_denied(text)
    assert mod._is_missing_remote_ref(text, "refs/heads/main") == claude_cloud._is_missing_remote_ref(
        text, "refs/heads/main"
    )


def test_bare_claude_missing_from_path_and_fallback_dirs_returns_not_found(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    fake_git = _write_fake_git(tmp_path / "git-bin", state)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    expected_not_found = {"ok": False, "kind": "not_found", "error": "claude binary is not installed"}

    ver = mod.dispatch({"op": "version", "claude_binary": "claude"}, environ=env, home=home)
    assert ver == expected_not_found

    stopped = mod.dispatch(
        {"op": "stop", "agent_id": "session_01ABC", "claude_binary": "claude"},
        environ=env,
        home=home,
    )
    assert stopped == expected_not_found

    launched = mod.dispatch(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "run qa",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-missing-claude",
            "claude_binary": "claude",
            "git_binary": str(fake_git),
        },
        environ=env,
        home=home,
    )
    assert launched["ok"] is False
    assert launched["kind"] == "not_found"
    assert launched["error"] == "claude binary is not installed"
    assert launched["checkout"]

    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    non_exec = local_bin / "claude"
    non_exec.write_text("#!/bin/sh\necho 2.1.323\n", encoding="utf-8")
    non_exec.chmod(0o644)

    ver_non_exec = mod.dispatch({"op": "version", "claude_binary": "claude"}, environ=env, home=home)
    assert ver_non_exec == expected_not_found


def test_bare_claude_fallback_via_isolated_no_site_python_under_minimal_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    state = tmp_path / "state"
    _write_fake_claude(local_bin, state)
    fake_git = _write_fake_git(tmp_path / "git-bin", state)

    locked = tmp_path / "locked-config"
    locked.mkdir()
    locked.chmod(0o000)
    env = {**_poisoned_env(home), "PATH": "/usr/bin:/bin"}
    try:
        ver = _run_isolated(
            {"op": "version", "claude_binary": "claude", "config_dir": str(locked)},
            env=env,
            no_site=True,
        )
        assert ver["ok"] is True
        assert ver["version"] == "2.1.323"

        stopped = _run_isolated(
            {
                "op": "stop",
                "agent_id": "session_01ABC",
                "claude_binary": "claude",
                "config_dir": str(locked),
            },
            env=env,
            no_site=True,
        )
        assert stopped["ok"] is True

        launched = _run_isolated(
            {
                "op": "launch",
                "repo": "acme/widget",
                "base_ref": "main",
                "remote_url": "https://github.com/acme/widget.git",
                "brief": "fallback no-site check",
                "work_root": str(tmp_path / "work"),
                "repo_cache": str(tmp_path / "cache"),
                "lane_id": "lane-no-site-fallback",
                "accounts": [{"config_dir": str(locked)}],
                "claude_binary": "claude",
                "git_binary": str(fake_git),
            },
            env=env,
            no_site=True,
        )
        assert launched["ok"] is True

        calls = [json.loads(line) for line in (state / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(calls) == 3
        for call in calls:
            assert call["env"]["CLAUDE_CONFIG_DIR"] == str(locked)
            assert str(local_bin) in call["env"]["PATH"].split(os.pathsep)
            for forbidden in (*FORBIDDEN_ENV_VARS, *WORKER_SECRET_VARS):
                assert forbidden not in call["env"]
    finally:
        locked.chmod(stat.S_IRWXU)

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    missing = _run_isolated(
        {"op": "version", "claude_binary": "claude"},
        env={"HOME": str(empty_home), "PATH": "/usr/bin:/bin"},
        no_site=True,
    )
    assert missing == {"ok": False, "kind": "not_found", "error": "claude binary is not installed"}


def test_bare_claude_fallback_never_touches_config_dir_or_forbidden_host_subpaths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    state = tmp_path / "state"
    _write_fake_claude(local_bin, state)
    fake_git = _write_fake_git(tmp_path / "git-bin", state)

    sentinel_path = tmp_path / "untouchable-claude-config"
    sentinel_dir = str(sentinel_path)
    sentinel_dirs = tuple(dict.fromkeys((sentinel_dir, str(sentinel_path.resolve()))))
    local_bin_dirs = tuple(dict.fromkeys((str(local_bin), str(local_bin.resolve()))))
    forbidden_dirs = tuple(
        dict.fromkeys(
            str(base / sub)
            for base in (home, home.resolve(), empty_home, empty_home.resolve())
            for sub in mod._FORBIDDEN_HOST_SUBPATHS
        )
    )

    touched_config: list[tuple[str, str]] = []
    touched_forbidden: list[tuple[str, str]] = []
    probed_local_bin: list[tuple[str, str]] = []

    def _matches(text: str, prefix: str) -> bool:
        return text == prefix or text.startswith(prefix + os.sep)

    for target, attr in (
        (os, "stat"),
        (os, "lstat"),
        (os, "access"),
        (os, "open"),
        (os, "listdir"),
        (os, "scandir"),
        (builtins, "open"),
    ):
        orig: Callable[..., object] = getattr(target, attr)
        label = f"{target.__name__}.{attr}"

        def _make_spy(fn: Callable[..., object], name: str) -> Callable[..., object]:
            def _spy(*args: object, **kwargs: object) -> object:
                candidate = args[0] if args else kwargs.get("path", kwargs.get("file"))
                if isinstance(candidate, (str, bytes, os.PathLike)):
                    text = os.fsdecode(candidate)
                    if any(_matches(text, prefix) for prefix in sentinel_dirs):
                        touched_config.append((name, text))
                    if any(_matches(text, prefix) for prefix in forbidden_dirs):
                        touched_forbidden.append((name, text))
                    if any(_matches(text, prefix) for prefix in local_bin_dirs):
                        probed_local_bin.append((name, text))
                return fn(*args, **kwargs)

            return _spy

        monkeypatch.setattr(target, attr, _make_spy(orig, label))

    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    assert mod.dispatch(
        {"op": "version", "claude_binary": "claude", "config_dir": sentinel_dir},
        environ=env,
        home=home,
    )["ok"] is True
    assert mod.dispatch(
        {"op": "stop", "agent_id": "session_01ABC", "claude_binary": "claude", "config_dir": sentinel_dir},
        environ=env,
        home=home,
    )["ok"] is True
    assert probed_local_bin, "expected fallback to probe $HOME/.local/bin"
    assert touched_config == [], f"config_dir was touched on disk: {touched_config}"
    assert touched_forbidden == [], f"forbidden host subpath was touched: {touched_forbidden}"

    empty_env = {"HOME": str(empty_home), "PATH": "/usr/bin:/bin"}
    expected_not_found = {"ok": False, "kind": "not_found", "error": "claude binary is not installed"}
    assert mod.dispatch(
        {"op": "version", "claude_binary": "claude", "config_dir": sentinel_dir},
        environ=empty_env,
        home=empty_home,
    ) == expected_not_found
    assert mod.dispatch(
        {"op": "stop", "agent_id": "session_01ABC", "claude_binary": "claude", "config_dir": sentinel_dir},
        environ=empty_env,
        home=empty_home,
    ) == expected_not_found
    assert touched_config == [], f"config_dir was touched on disk: {touched_config}"
    assert touched_forbidden == [], f"forbidden host subpath was touched: {touched_forbidden}"

    probed_local_bin.clear()
    launched = mod.dispatch(
        {
            "op": "launch",
            "repo": "acme/widget",
            "base_ref": "main",
            "remote_url": "https://github.com/acme/widget.git",
            "brief": "fallback spy test",
            "work_root": str(tmp_path / "work"),
            "repo_cache": str(tmp_path / "cache"),
            "lane_id": "lane-fallback-spy",
            "accounts": [{"config_dir": sentinel_dir}],
            "claude_binary": "claude",
            "git_binary": str(fake_git),
        },
        environ=env,
        home=home,
    )
    assert launched["ok"] is True
    assert probed_local_bin, "expected launch fallback to probe $HOME/.local/bin"
    assert touched_config == [], f"config_dir was touched on disk: {touched_config}"
    forbidden_reads = [
        entry
        for entry in touched_forbidden
        if entry[0] in {"os.open", "os.listdir", "os.scandir", "os.access", "builtins.open"}
    ]
    assert forbidden_reads == [], f"forbidden host subpath was opened, listed, or accessed: {forbidden_reads}"
