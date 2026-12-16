from __future__ import annotations

import configparser
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TIMER_PATH = ROOT / "deploy/factory-qa-benchmark.timer"
SERVICE_PATH = ROOT / "deploy/factory-qa-benchmark.service"
SCRIPT_PATH = ROOT / "deploy/qa-benchmark.sh"
WEEKLY_TIMER_PATH = ROOT / "deploy/factory-weekly-eval.timer"
WEEKLY_SERVICE_PATH = ROOT / "deploy/factory-weekly-eval.service"


def _parse_unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def _init_repo(repo: Path, files: dict[str, str] | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for rel, content in (files or {"README.md": "clean\n"}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Factory Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "initial",
        ],
        check=True,
    )
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "refs/heads/main"], text=True
    ).strip()


def _write_stub_python(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _base_env(tmp_path: Path, repo: Path, python_bin: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    state = tmp_path / "state"
    scratch_base = tmp_path / "tmp"
    home.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    scratch_base.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(scratch_base),
        "ORCH_STATE_DIR": str(state),
        "ORCH_QA_BENCHMARK_REPO": str(repo),
        "ORCH_QA_BENCHMARK_PYTHON": str(python_bin),
    }
    env.update(extra)
    return env


def _utc_calendar_datetimes(output: str) -> list[datetime]:
    stamps = dict.fromkeys(
        re.findall(r"\b(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+UTC\b", output)
    )
    return [datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S") for stamp in stamps]


def test_timer_schedule_and_persistence() -> None:
    unit = _parse_unit(TIMER_PATH)
    on_calendar = unit.get("Timer", "OnCalendar")
    assert on_calendar == "*-*-* 00,06,12,18:37:00 UTC"
    assert unit.get("Timer", "Persistent") == "true"
    assert unit.get("Timer", "AccuracySec") == "1min"
    assert unit.get("Timer", "Unit") == "factory-qa-benchmark.service"
    assert unit.get("Install", "WantedBy") == "timers.target"

    match = re.fullmatch(r"\*-\*-\* ([0-9,]+):(\d{2}):(\d{2}) UTC", on_calendar)
    assert match is not None
    slots = [f"{hour}:{match.group(2)}:{match.group(3)}" for hour in match.group(1).split(",")]
    assert slots == ["00:37:00", "06:37:00", "12:37:00", "18:37:00"]

    for label in ("Iter.", "Iteration"):
        sample = (
            "Normalized form: *-*-* 00,06,12,18:37:00 UTC\n"
            "    Next elapse: Wed 2026-12-16 18:37:00 UTC\n"
            f"     {label} #2: Thu 2026-12-17 00:37:00 UTC\n"
            f"     {label} #3: Thu 2026-12-17 06:37:00 UTC\n"
            f"     {label} #4: Thu 2026-12-17 12:37:00 UTC\n"
        )
        parsed = _utc_calendar_datetimes(sample)
        assert sorted(dt.strftime("%H:%M:%S") for dt in parsed) == [
            "00:37:00",
            "06:37:00",
            "12:37:00",
            "18:37:00",
        ]

    analyze = shutil.which("systemd-analyze")
    if analyze is not None:
        result = subprocess.run(
            [analyze, "calendar", "--iterations=4", on_calendar],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TZ": "UTC"},
        )
        elapses = _utc_calendar_datetimes(result.stdout)
        assert len(elapses) == 4, result.stdout
        assert all(
            b - a == timedelta(hours=6) for a, b in zip(elapses, elapses[1:])
        ), result.stdout
        observed = sorted(dt.strftime("%H:%M:%S") for dt in elapses)
        assert observed == ["00:37:00", "06:37:00", "12:37:00", "18:37:00"], result.stdout

    weekly_timer = _parse_unit(WEEKLY_TIMER_PATH)
    weekly_service = _parse_unit(WEEKLY_SERVICE_PATH)
    assert weekly_timer.get("Timer", "Unit") == "factory-weekly-eval.service"
    assert "weekly-eval.sh" in weekly_service.get("Service", "ExecStart")
    assert "qa-benchmark" not in WEEKLY_TIMER_PATH.read_text(encoding="utf-8")
    assert "qa-benchmark" not in WEEKLY_SERVICE_PATH.read_text(encoding="utf-8")


def test_service_unit_bounds_and_isolation(tmp_path: Path) -> None:
    text = SERVICE_PATH.read_text(encoding="utf-8")
    unit = _parse_unit(SERVICE_PATH)
    assert unit.get("Service", "Type") == "oneshot"
    assert unit.get("Service", "TimeoutStartSec") == "30m"
    assert not unit.has_option("Service", "RuntimeMaxSec")
    assert unit.get("Service", "PrivateTmp") == "yes"

    exec_starts = [
        line.split("=", 1)[1].strip()
        for line in text.splitlines()
        if line.strip().startswith("ExecStart=")
    ]
    expected_exec = (
        "/usr/bin/env -i HOME=%h PATH=/usr/bin:/bin LANG=C.UTF-8 "
        "%h/factory/deploy/qa-benchmark.sh run"
    )
    assert exec_starts == [expected_exec]

    forbidden_directives = (
        "EnvironmentFile=",
        "ExecStartPre=",
        "ExecStartPost=",
        "PassEnvironment=",
    )
    for directive in forbidden_directives:
        assert directive not in text

    forbidden_tokens = (
        "ORCH_",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "FACTORY_WEBHOOK",
        "ANTHROPIC",
        "OPENAI",
        "CURSOR",
        "GEMINI",
        "LINEAR",
        "CREDENTIAL",
        "SECRET",
        "TOKEN",
        ".env",
    )
    upper = text.upper()
    for token in forbidden_tokens:
        assert token.upper() not in upper

    mode = SCRIPT_PATH.stat().st_mode
    assert mode & stat.S_IXUSR

    fake_home = tmp_path / "unit-home"
    fake_repo = fake_home / "factory"
    _init_repo(
        fake_repo,
        {
            "deploy/qa-benchmark.sh": SCRIPT_PATH.read_text(encoding="utf-8"),
            "README.md": "clean\n",
        },
    )
    (fake_repo / "deploy/qa-benchmark.sh").chmod(0o755)
    fake_venv_py = fake_home / ".local/share/factory/venv/bin/python"
    fake_venv_py.parent.mkdir(parents=True, exist_ok=True)
    fake_venv_py.write_text(
        f"#!{sys.executable}\nimport json, os\nprint(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )
    fake_venv_py.chmod(0o755)
    cmd = shlex.split(exec_starts[0].replace("%h", str(fake_home)))
    poisoned = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(fake_home),
        "ORCH_CONFIG": "synthetic-config",
        "ORCH_DB": str(tmp_path / "prod" / "orch.db"),
        "GH_TOKEN": "ghp_secret_token",
        "FACTORY_WEBHOOK_SECRET": "webhook_secret",
    }
    res = subprocess.run(cmd, env=poisoned, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    child_env = json.loads(res.stdout)
    assert set(child_env) == {"HOME", "TMPDIR", "PATH", "LANG"}
    assert "ORCH_CONFIG" not in child_env


def test_no_duplicate_concurrent_runs(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    _init_repo(repo)
    marker = tmp_path / "invocations.log"
    stub = _write_stub_python(
        tmp_path / "stub-python",
        f'printf "ran\\n" >> "{marker}"\nprintf \'{{"status":"passed"}}\\n\'',
    )
    env = _base_env(tmp_path, repo, stub)

    lock_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    lock_dir.mkdir(parents=True, mode=0o700)
    lock_file = lock_dir / "lock"
    with lock_file.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        skipped = subprocess.run(
            [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
        )
        assert skipped.returncode == 0, skipped.stderr
        assert skipped.stdout.strip() == "skipped: run in progress"
        assert skipped.stderr == ""
        assert not marker.exists()
        assert not list(Path(env["TMPDIR"]).iterdir())

    fresh_state = tmp_path / "fresh-state"
    env["ORCH_STATE_DIR"] = str(fresh_state)
    slow_stub = _write_stub_python(
        tmp_path / "slow-stub-python",
        f'printf "ran\\n" >> "{marker}"\nsleep 1\nprintf \'{{"status":"passed"}}\\n\'',
    )
    env["ORCH_QA_BENCHMARK_PYTHON"] = str(slow_stub)

    first = subprocess.Popen(
        [str(SCRIPT_PATH), "run"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    deadline = time.monotonic() + 5.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), "first invocation did not reach child stub"

    second = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )
    first_out, first_err = first.communicate(timeout=15)

    assert first.returncode == 0, first_err
    assert json.loads(first_out) == {"status": "passed"}
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "skipped: run in progress"
    assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]
    assert stat.S_IMODE((fresh_state / "qa-benchmark").stat().st_mode) == 0o700


def test_lock_held_after_wrapper_sigkill(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    _init_repo(repo)
    pid_log = tmp_path / "pids.log"
    stop_file = tmp_path / "stop"
    hold_stub = _write_stub_python(
        tmp_path / "hold-python",
        f'printf "%s\\n" "$$" >> "{pid_log}"\n'
        f'while [ ! -f "{stop_file}" ]; do sleep 0.05; done\n'
        'printf \'{"status":"passed"}\\n\'',
    )
    fast_stub = _write_stub_python(
        tmp_path / "fast-python",
        f'printf "second\\n" >> "{pid_log}"\nprintf \'{{"status":"passed"}}\\n\'',
    )
    env = _base_env(tmp_path, repo, hold_stub)

    first = subprocess.Popen(
        [str(SCRIPT_PATH), "run"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if pid_log.exists() and pid_log.read_text(encoding="utf-8").strip():
                child_pid = int(pid_log.read_text(encoding="utf-8").splitlines()[0])
                break
            time.sleep(0.05)
        assert child_pid is not None, "first invocation did not launch child stub"

        first.kill()
        first.wait(timeout=5)
        os.kill(child_pid, 0)

        retry_env = dict(env, ORCH_QA_BENCHMARK_PYTHON=str(fast_stub))
        second = subprocess.run(
            [str(SCRIPT_PATH), "run"], env=retry_env, capture_output=True, text=True, check=False
        )
        assert second.returncode == 0, second.stderr
        assert second.stdout.strip() == "skipped: run in progress"
        assert second.stderr == ""
        assert pid_log.read_text(encoding="utf-8").splitlines() == [str(child_pid)]

        stop_file.write_text("go\n", encoding="utf-8")
        exit_deadline = time.monotonic() + 5.0
        while time.monotonic() < exit_deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)

        third_out = ""
        acquire_deadline = time.monotonic() + 5.0
        while time.monotonic() < acquire_deadline:
            third = subprocess.run(
                [str(SCRIPT_PATH), "run"],
                env=retry_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert third.returncode == 0, third.stderr
            third_out = third.stdout.strip()
            if third_out != "skipped: run in progress":
                break
            time.sleep(0.05)
        assert json.loads(third_out) == {"status": "passed"}
    finally:
        stop_file.write_text("go\n", encoding="utf-8")
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)


def test_setup_commands_receive_no_production_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    trace_log = tmp_path / "setup-trace.jsonl"

    shimmed_tools: list[str] = []
    for tool in ("git", "timeout", "flock"):
        real_tool = shutil.which(tool)
        if real_tool is None:
            continue
        shimmed_tools.append(tool)
        shim = shim_dir / tool
        shim.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(trace_log)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'tool': {tool!r}, 'argv': sys.argv[1:], 'env': dict(os.environ)}}) + '\\n')\n"
            f"os.execv({real_tool!r}, [{real_tool!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

    stub = _write_stub_python(
        tmp_path / "stub-python",
        'printf \'{"status":"passed"}\\n\'',
    )
    env = _base_env(
        tmp_path,
        repo,
        stub,
        PATH=f"{shim_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        ORCH_CONFIG="synthetic-config",
        ORCH_DB=str(tmp_path / "prod" / "orch.db"),
        GH_TOKEN="ghp_secret_token",
        GITHUB_TOKEN="ghp_secret_token_2",
        FACTORY_WEBHOOK_SECRET="webhook_secret",
        ANTHROPIC_API_KEY="sk-ant-secret",
        PYTHONPATH="/poison/pythonpath",
        GIT_DIR=str(tmp_path / "foreign-git"),
        GIT_CONFIG_GLOBAL=str(tmp_path / "poison.gitconfig"),
    )

    result = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "passed"}

    records = [
        json.loads(line)
        for line in trace_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_tool: dict[str, list[dict[str, object]]] = {}
    for rec in records:
        by_tool.setdefault(str(rec["tool"]), []).append(rec)

    assert len(by_tool.get("git", [])) == 3
    if "timeout" in shimmed_tools:
        assert len(by_tool.get("timeout", [])) == 1
    if "flock" in shimmed_tools:
        assert len(by_tool.get("flock", [])) == 1

    forbidden = {
        "ORCH_CONFIG",
        "ORCH_DB",
        "ORCH_STATE_DIR",
        "ORCH_QA_BENCHMARK_REPO",
        "ORCH_QA_BENCHMARK_PYTHON",
        "ORCH_QA_BENCHMARK_TIMEOUT",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "FACTORY_WEBHOOK_SECRET",
        "ANTHROPIC_API_KEY",
        "PYTHONPATH",
        "GIT_DIR",
    }
    for rec in records:
        seen_env = rec["env"]
        assert isinstance(seen_env, dict)
        assert not (forbidden & set(seen_env)), (rec["tool"], rec["argv"], seen_env)
        assert seen_env.get("HOME") != env["HOME"], (rec["tool"], seen_env)
        if rec["tool"] == "git":
            assert seen_env.get("GIT_CONFIG_NOSYSTEM") == "1"
            assert seen_env.get("GIT_CONFIG_GLOBAL") == "/dev/null"


def test_clean_env_and_bounded_timeout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    inspect_stub = tmp_path / "inspect-python"
    inspect_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        'print(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd()}))\n',
        encoding="utf-8",
    )
    inspect_stub.chmod(0o755)
    env = _base_env(
        tmp_path,
        repo,
        inspect_stub,
        ORCH_DB=str(tmp_path / "prod" / "orch.db"),
        ORCH_CONFIG=str(tmp_path / "prod" / "orch.yml"),
        GH_TOKEN="ghp_secret_token",
        GITHUB_TOKEN="ghp_secret_token_2",
        FACTORY_WEBHOOK_SECRET="webhook_secret",
        ANTHROPIC_API_KEY="sk-ant-secret",
        PYTHONPATH="/poison/pythonpath",
        GIT_DIR=str(tmp_path / "foreign-git"),
    )

    result = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""

    payload = json.loads(result.stdout)
    assert payload["argv"] == ["-I", "scripts/qa_benchmark.py", "run", "--format", "json"]

    child_env = payload["env"]
    leaked = {
        "ORCH_DB",
        "ORCH_CONFIG",
        "ORCH_STATE_DIR",
        "ORCH_QA_BENCHMARK_REPO",
        "ORCH_QA_BENCHMARK_PYTHON",
        "ORCH_QA_BENCHMARK_TIMEOUT",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "FACTORY_WEBHOOK_SECRET",
        "ANTHROPIC_API_KEY",
        "PYTHONPATH",
        "GIT_DIR",
    }
    assert not (leaked & set(child_env))
    assert set(child_env) == {"HOME", "TMPDIR", "PATH", "LANG"}
    assert child_env["LANG"] == "C.UTF-8"
    assert child_env["PATH"] == f"{inspect_stub.parent.resolve()}:/usr/bin:/bin"
    assert Path(child_env["HOME"]) != Path(env["HOME"])
    assert Path(child_env["HOME"]).is_relative_to(Path(child_env["TMPDIR"]))
    assert Path(child_env["TMPDIR"]).is_relative_to(Path(env["TMPDIR"]).resolve())
    assert Path(payload["cwd"]).is_relative_to(Path(child_env["TMPDIR"]))
    assert not Path(child_env["TMPDIR"]).exists()
    assert not list(Path(env["TMPDIR"]).iterdir())

    hang_stub = _write_stub_python(tmp_path / "hang-python", "exec sleep 30")
    timeout_env = _base_env(tmp_path, repo, hang_stub, ORCH_QA_BENCHMARK_TIMEOUT="1s")
    started = time.monotonic()
    timed_out = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=timeout_env, capture_output=True, text=True, check=False
    )
    elapsed = time.monotonic() - started
    assert timed_out.returncode == 124, timed_out.stderr
    assert elapsed < 15.0
    assert not list(Path(timeout_env["TMPDIR"]).iterdir())


def test_dirty_working_tree_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    manifest_rel = "tests/fixtures/qa_provider_trial/manifest.sha256"
    main_sha = _init_repo(repo, {manifest_rel: "clean-digest\n", "README.md": "v1\n"})

    (repo / manifest_rel).write_text("dirty-unstaged\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("should-not-appear\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feature/dirty"], check=True)
    (repo / "README.md").write_text("staged-on-other-branch\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)

    probe_stub = _write_stub_python(
        tmp_path / "probe-python",
        f'exec "{sys.executable}" -c \''
        "import json, pathlib, subprocess; "
        "head = subprocess.check_output([\"git\", \"rev-parse\", \"HEAD\"], text=True).strip(); "
        "status = subprocess.check_output([\"git\", \"status\", \"--porcelain\"], text=True); "
        "sym = subprocess.run([\"git\", \"symbolic-ref\", \"-q\", \"HEAD\"], capture_output=True); "
        f"manifest = pathlib.Path({json.dumps(manifest_rel)}).read_text(encoding=\"utf-8\"); "
        "readme = pathlib.Path(\"README.md\").read_text(encoding=\"utf-8\"); "
        "print(json.dumps({"
        "\"head\": head, \"status\": status, \"detached\": sym.returncode != 0, "
        "\"manifest\": manifest, \"readme\": readme, "
        "\"untracked\": pathlib.Path(\"untracked.txt\").exists()}))'",
    )
    env = _base_env(tmp_path, repo, probe_stub)

    result = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed == {
        "head": main_sha,
        "status": "",
        "detached": True,
        "manifest": "clean-digest\n",
        "readme": "v1\n",
        "untracked": False,
    }
    assert not list(Path(env["TMPDIR"]).iterdir())


@pytest.mark.parametrize("target", ["state_root", "state_child", "config_root", "config_child"])
def test_refuses_unsafe_scratch_dir(tmp_path: Path, target: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker = tmp_path / "python-invoked"
    stub = _write_stub_python(tmp_path / "stub-python", f'touch "{marker}"')
    env = _base_env(tmp_path, repo, stub)

    state_dir = Path(env["ORCH_STATE_DIR"])
    config_dir = Path(env["HOME"]) / ".config"
    config_dir.mkdir(parents=True, exist_ok=True)
    unsafe_map = {
        "state_root": state_dir,
        "state_child": state_dir / "nested-tmp",
        "config_root": config_dir,
        "config_child": config_dir / "factory",
    }
    unsafe_tmp = unsafe_map[target]
    unsafe_tmp.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(unsafe_tmp)

    result = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert not marker.exists()
    assert "scratch" in result.stderr.lower()


def test_changed_manifest_is_a_visible_stop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "--quiet", str(ROOT), str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-B", "main"], check=True)

    digest_file = repo / "tests/fixtures/qa_provider_trial/manifest.sha256"
    original = digest_file.read_text(encoding="ascii").strip()
    digest_file.write_text("0" * 16 + original[16:] + "\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", str(digest_file)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Factory Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "alter frozen manifest digest",
        ],
        check=True,
    )

    env = _base_env(tmp_path, repo, Path(sys.executable))
    result = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 1, result.stderr
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["status"] == "failed"
    assert report["digest_valid"] is False
    assert "manifest-digest-mismatch" in report["failure_reasons"]
    assert not list(Path(env["TMPDIR"]).iterdir())
