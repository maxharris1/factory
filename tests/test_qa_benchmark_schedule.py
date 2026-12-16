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
import struct
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.qa_benchmark import FIXTURES, REQUIRED_CONTROLS, format_revision, is_passing_report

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


def _passing_report(sha: str, finished: str = "12:00:00") -> dict:
    return {
        "schema_version": 1, "source": "offline-control-suite", "status": "passed",
        "started_at_utc": f"2026-12-16T{finished}Z", "finished_at_utc": f"2026-12-16T{finished}Z",
        "elapsed_seconds": 0.0, "revision": bytes.fromhex(sha).hex(":", 4),
        "manifest_digest": (FIXTURES / "manifest.sha256").read_text().strip(), "digest_valid": True,
        "routing_verdict": "inconclusive", "routing_favors": None, "gate_effect": "none",
        "controls": dict.fromkeys(REQUIRED_CONTROLS, "passed"), "failure_reasons": [],
        "counts": {
            "controls_required": 10, "controls_passed": 10, "controls_failed": 0,
            "controls_skipped": 0, "controls_missing": 0,
            "synthetic_arms": 6, "stopped_synthetic_arms": 6, "comparable_pairs": 2,
            "agreed_pairs": 2, "disagreed_pairs": 0, "setup_exclusions": 2,
            "provider_launches": 0, "github_comments": 0,
            "blind_control_checks": 5, "outcome_replay_checks": 4,
        },
    }


def _emit(report: dict) -> str:
    return f"echo {shlex.quote(json.dumps(report))}"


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
    sha = _init_repo(
        fake_repo,
        {
            "deploy/qa-benchmark.sh": SCRIPT_PATH.read_text(encoding="utf-8"),
            "scripts/qa_benchmark.py": (ROOT / "scripts/qa_benchmark.py").read_text(),
            "README.md": "clean\n",
        },
    )
    (fake_repo / "deploy/qa-benchmark.sh").chmod(0o755)
    fake_venv_py = fake_home / ".local/share/factory/venv/bin/python"
    fake_venv_py.parent.mkdir(parents=True, exist_ok=True)
    observation = tmp_path / "service-env"
    fake_venv_py.write_text(
        f"#!{sys.executable}\nimport json, os, pathlib\n"
        f"pathlib.Path({str(observation)!r}).write_text(json.dumps(dict(os.environ)))\n"
        f"print({json.dumps(_passing_report(sha))!r})\n",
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
    child_env = json.loads(observation.read_text())
    assert set(child_env) == {"HOME", "TMPDIR", "PATH", "LANG"}
    assert "ORCH_CONFIG" not in child_env


def test_first_install_runbook_matches_service() -> None:
    guide = (ROOT / "docs/architecture/qa-benchmark-ops.md").read_text()
    commands = [shlex.split(line) for line in guide.splitlines() if line.startswith("/usr/bin/env -i ")]
    service = _parse_unit(SERVICE_PATH).get("Service", "ExecStart")
    manual = shlex.split(service.replace("%h", "$HOME"))
    assert manual in commands
    assert [*manual[:-1], "status"] in commands


@pytest.fixture
def weekly_units(tmp_path: Path) -> Path:
    units = tmp_path / "stage/systemd/user"
    units.mkdir(parents=True)
    for weekly in (WEEKLY_SERVICE_PATH, WEEKLY_TIMER_PATH):
        shutil.copy(weekly, units)
    return units


@pytest.fixture
def staged_units(weekly_units: Path) -> Path:
    units = weekly_units
    (units / "control.service").write_text("[Service]\nExecStart=/old/qa-benchmark.sh run\n")
    (units / "custom.timer").write_text("[Timer]\nOnCalendar=daily\nUnit=control.service\n")
    return units


def _migrate(units: Path, action: str) -> subprocess.CompletedProcess:
    stage = units.parents[1]
    marker = stage.parent / "called"
    ctl = _write_stub_python(stage.parent / "systemctl", f'touch "{marker}"\nexit 1')
    result = subprocess.run(
        [str(SCRIPT_PATH), "units", action, str(stage)],
        env={
            "PATH": f"{ctl.parent}:{os.environ['PATH']}",
            "HOME": str(stage.parent),
            "ORCH_SYSTEMCTL": str(ctl),
        },
        capture_output=True, text=True,
    )
    assert not marker.exists()
    return result


def _snapshot(stage: Path) -> dict[Path, bytes | str]:
    contents = {}
    for path in stage.rglob("*"):
        if path.is_symlink():
            value = os.readlink(path)
        else:
            value = path.read_bytes() if path.is_file() else "directory"
        contents[path.relative_to(stage)] = value
    return contents


@pytest.mark.parametrize("action", ["plan", "upgrade"])
def test_first_install_cannot_use_migration(weekly_units: Path, action: str) -> None:
    stage = weekly_units.parents[1]
    before = _snapshot(stage)
    result = _migrate(weekly_units, action)
    assert result.returncode == 1
    assert "expected exactly one offline benchmark service and one timer" in result.stderr
    assert _snapshot(stage) == before


@pytest.fixture
def first_install_units(weekly_units: Path) -> Path:
    wants = weekly_units / "timers.target.wants"
    wants.mkdir()
    (wants / WEEKLY_TIMER_PATH.name).symlink_to("../" + WEEKLY_TIMER_PATH.name)
    return weekly_units


def _stage_first_pair(units: Path, rollback: ExitStack) -> None:
    wants = units / "timers.target.wants"
    reviewed = {units / WEEKLY_TIMER_PATH.name, units / WEEKLY_SERVICE_PATH.name, wants, wants / WEEKLY_TIMER_PATH.name}
    for path in units.rglob("*"):
        if path not in reviewed and path not in (units / SERVICE_PATH.name, units / TIMER_PATH.name):
            raise FileExistsError(path)
    for source in (SERVICE_PATH, TIMER_PATH):
        target = units / source.name
        with target.open("xb") as dest:
            rollback.callback(target.unlink)
            dest.write(source.read_bytes())
        assert target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("conflict", ["duplicate", "other-pair", "service", "timer", "dangling-link", "enabled"])
def test_first_install_refuses_conflict(first_install_units: Path, conflict: str) -> None:
    units = first_install_units
    if conflict == "duplicate":
        (units / "extra.timer").write_text(f"[Timer]\nUnit={SERVICE_PATH.name}\n")
    elif conflict == "other-pair":
        shutil.copy(SERVICE_PATH, units / "other.service")
        (units / "other.timer").write_text("[Timer]\nOnCalendar=daily\n")
    elif conflict == "service":
        (units / SERVICE_PATH.name).write_text("[Service]\nExecStart=/other/service\n")
    elif conflict == "timer":
        (units / TIMER_PATH.name).write_text(f"[Timer]\nUnit={WEEKLY_SERVICE_PATH.name}\n")
    elif conflict == "enabled":
        (units / "timers.target.wants" / TIMER_PATH.name).symlink_to("../" + TIMER_PATH.name)
    else:
        (units / SERVICE_PATH.name).symlink_to("absent")
    before = _snapshot(units)
    with pytest.raises(FileExistsError), ExitStack() as rollback:
        _stage_first_pair(units, rollback)
    assert _snapshot(units) == before


def _manual_pass(
    bench: Path, revision: str, previous: set[Path], started: datetime,
    run: subprocess.CompletedProcess, status: subprocess.CompletedProcess,
) -> bool:
    if run.returncode or status.returncode or run.stdout.strip() == "skipped: run in progress":
        return False
    latest = json.loads((bench / "latest.json").read_text())
    sample = bench / "runs" / latest["sample_file"]
    return (
        set((bench / "runs").glob("*.json")) - previous == {sample}
        and json.loads(sample.read_text()) == latest
        and latest == dict(json.loads(run.stdout), sample_file=sample.name, checkout_revision=revision)
        and started <= datetime.fromisoformat(latest["started_at_utc"])
        and datetime.fromisoformat(latest["finished_at_utc"]) <= datetime.now(UTC)
        and is_passing_report(latest, revision)
        and latest["manifest_digest"] == (FIXTURES / "manifest.sha256").read_text().strip()
        and json.loads(status.stdout) == {
            "healthy": True, "reason": "ok", "latest_status": "passed",
            "last_success_at_utc": latest["finished_at_utc"],
        }
    )


def _local_main(home: Path, broken_control: bool) -> str:
    repo = home / "factory"
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    subprocess.run(["git", "pull", "-q", "--depth=1", ROOT, "HEAD"], cwd=repo, check=True)
    if broken_control:
        fixture = repo / FIXTURES.relative_to(ROOT) / "cursor_transport.json"
        data = json.loads(fixture.read_text())
        for key in ("probes", "browser_reports"):
            data[key]["clean"] = data[key]["unavailable-env"]
        fixture.write_text(json.dumps(data))
        subprocess.run([
            "git", "-c", "user.name=Factory Test", "-c", "user.email=test@example.com",
            "commit", "-qm", "break clean synthetic control", "--", fixture,
        ], cwd=repo, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "refs/heads/main"], cwd=repo, text=True).strip()
    return format_revision(sha)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("broken_control", [False, True], ids=["fresh", "failed-control"])
def test_first_install_manual_sample(first_install_units: Path, tmp_path: Path, broken_control: bool) -> None:
    home = tmp_path / "home"
    revision = _local_main(home, broken_control)
    python = home / ".local/share/factory/venv/bin/python"
    python.parent.mkdir(parents=True)
    _write_stub_python(python, f'exec {shlex.quote(sys.executable)} "$@"')
    bench = home / ".local/state/factory/qa-benchmark"
    units = first_install_units
    enabled = units / "timers.target.wants" / TIMER_PATH.name
    before = _snapshot(units)
    with ExitStack() as rollback:
        _stage_first_pair(units, rollback)
        service = _parse_unit(units / SERVICE_PATH.name).get("Service", "ExecStart")
        cmd = [arg.replace("%h", str(home)) for arg in shlex.split(service)]

        def invoke(action: str) -> subprocess.CompletedProcess:
            return subprocess.run([*cmd[:-1], action], cwd=home, env={}, capture_output=True, text=True)

        initial = invoke("status")
        assert initial.returncode == 1 and json.loads(initial.stdout)["reason"] == "never-run"
        previous = set((bench / "runs").glob("*.json"))
        started = datetime.now(UTC)
        run = invoke("run")
        status = invoke("status")
        report = json.loads(run.stdout)
        samples = set(_assert_private_tree(bench))
        assert len(samples) == 1
        assert not enabled.is_symlink()
        passed = _manual_pass(bench, revision, previous, started, run, status)
        if passed:
            enabled.symlink_to("../" + TIMER_PATH.name)
            rollback.callback(enabled.unlink)
        if broken_control:
            assert run.returncode == status.returncode == 1
            assert report["controls"]["synthetic-trial"] == "failed"
            assert json.loads(status.stdout)["reason"] == "latest-failed"
            assert not enabled.is_symlink()
        else:
            assert passed, (report, status.stdout)
            assert enabled.resolve(strict=True) == units / TIMER_PATH.name
            assert report["controls"] == dict.fromkeys(REQUIRED_CONTROLS, "passed")
            assert report["counts"]["provider_launches"] == report["counts"]["github_comments"] == 0
        history = _snapshot(bench)
    assert _snapshot(units) == before
    assert _snapshot(bench) == history

    if passed:
        retry = datetime.now(UTC)
        assert not _manual_pass(bench, revision, samples, started, run, status)
        assert not _manual_pass(bench, revision, previous, retry, run, status)
        with (bench / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            skipped = invoke("run")
        assert skipped.returncode == 0 and skipped.stdout.strip() == "skipped: run in progress"
        still_ok = invoke("status")
        assert still_ok.returncode == 0
        assert not _manual_pass(bench, revision, samples, retry, skipped, still_ok)
        assert _snapshot(bench) == history


@pytest.mark.parametrize("implicit", [False, True])
def test_units_plan_upgrade_and_rollback(staged_units: Path, implicit: bool) -> None:
    units = staged_units
    stage = units.parents[1]
    if implicit:
        (units / "custom.timer").rename(units / "control.timer")
        (units / "control.timer").write_text("[Timer]\nOnCalendar=daily\n")
        (units / "control.service").write_text(
            "[Service]\nExecStart=/usr/bin/python3 /old/qa_benchmark.py run --format json\n"
        )
    before = _snapshot(stage)
    plan = _migrate(units, "plan")
    assert plan.returncode == 0, plan.stderr
    assert "control.service" in plan.stdout and TIMER_PATH.name in plan.stdout
    assert _snapshot(stage) == before

    upgrade = _migrate(units, "upgrade")
    assert upgrade.returncode == 0, upgrade.stderr
    assert set(units.iterdir()) == {
        units / path.name for path in (SERVICE_PATH, TIMER_PATH, WEEKLY_SERVICE_PATH, WEEKLY_TIMER_PATH)
    }
    for path in (SERVICE_PATH, TIMER_PATH, WEEKLY_SERVICE_PATH, WEEKLY_TIMER_PATH):
        assert (units / path.name).read_bytes() == path.read_bytes()
    after = _snapshot(stage)
    assert _migrate(units, "upgrade").returncode == 1
    assert _snapshot(stage) == after

    rollback = _migrate(units, "rollback")
    assert rollback.returncode == 0, rollback.stderr
    assert _snapshot(stage) == before


@pytest.mark.parametrize("conflict", [
    "service", "timer", "link", "enabled", "duplicate", "canonical-target", "foreign",
    "rollback-edit", "rollback-collision", "rollback-duplicate", "live", "lookalike",
    "second-service", "specifier", "live-data", "live-alias",
])
def test_units_refuse_conflicts_without_writes(staged_units: Path, conflict: str) -> None:
    units = staged_units
    action = "rollback" if conflict.startswith("rollback-") else "upgrade"
    if action == "rollback":
        assert _migrate(units, "upgrade").returncode == 0
    if conflict in ("service", "rollback-edit"):
        (units / SERVICE_PATH.name).write_text("[Service]\nExecStart=/other/service\n")
    elif conflict == "timer":
        (units / TIMER_PATH.name).write_text("[Timer]\nUnit=factory-weekly-eval.service\n")
    elif conflict == "link":
        (units / SERVICE_PATH.name).symlink_to("absent")
    elif conflict == "enabled":
        wants = units / "timers.target.wants"
        wants.mkdir()
        (wants / "custom.timer").symlink_to("../custom.timer")
    elif conflict in ("foreign", "rollback-collision"):
        (units / "control.service").write_text("[Service]\nExecStart=/other/service\n")
    elif conflict in ("live", "live-data", "live-alias"):
        home = units.parents[2]
        if conflict == "live":
            units = units.parents[1].rename(home / ".config") / "systemd/user"
        else:
            live = home / (".local/share" if conflict == "live-data" else ".config")
            (live / "systemd").mkdir(parents=True)
            (live / "systemd/user").symlink_to(units)
    elif conflict == "lookalike":
        (units / "control.service").write_text("[Service]\nExecStart=/bin/echo qa-benchmark.sh run\n")
    elif conflict == "second-service":
        (units / "second.service").write_bytes((units / "control.service").read_bytes())
        (units / "second.timer").write_text("[Timer]\nOnCalendar=hourly\n")
    elif conflict == "specifier":
        (units / "control.timer").write_text("[Timer]\nUnit=%p.service\n")
    else:
        target = SERVICE_PATH.name if conflict == "canonical-target" else "control.service"
        (units / "extra.timer").write_text(f"[Timer]\nUnit={target}\n")
    before = _snapshot(units.parents[1])
    assert _migrate(units, action).returncode == 1
    assert _snapshot(units.parents[1]) == before


def test_no_duplicate_concurrent_runs(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo))
    marker = tmp_path / "invocations.log"
    stub = _write_stub_python(
        tmp_path / "stub-python",
        f'printf "ran\\n" >> "{marker}"\n{_emit(report)}',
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
        f'printf "ran\\n" >> "{marker}"\nsleep 1\n{_emit(report)}',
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
    assert json.loads(first_out) == report
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "skipped: run in progress"
    assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]
    assert stat.S_IMODE((fresh_state / "qa-benchmark").stat().st_mode) == 0o700


def test_lock_held_after_wrapper_sigkill(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo))
    pid_log = tmp_path / "pids.log"
    stop_file = tmp_path / "stop"
    hold_stub = _write_stub_python(
        tmp_path / "hold-python",
        f'printf "%s\\n" "$$" >> "{pid_log}"\n'
        f'while [ ! -f "{stop_file}" ]; do sleep 0.05; done\n{_emit(report)}',
    )
    fast_stub = _write_stub_python(
        tmp_path / "fast-python",
        f'printf "second\\n" >> "{pid_log}"\n{_emit(report)}',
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
        assert json.loads(third_out) == report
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
    report = _passing_report(_init_repo(repo))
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

    stub = _write_stub_python(tmp_path / "stub-python", _emit(report))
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
    assert json.loads(result.stdout) == report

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
    report = _passing_report(_init_repo(repo))
    observation = tmp_path / "observed"
    inspect_stub = tmp_path / "inspect-python"
    inspect_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        'payload = {"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd()}\n'
        f"pathlib.Path({str(observation)!r}).write_text(json.dumps(payload))\n"
        f"print({json.dumps(report)!r})\n",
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

    payload = json.loads(observation.read_text())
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

    observation = tmp_path / "observed"
    probe_stub = _write_stub_python(
        tmp_path / "probe-python",
        f'"{sys.executable}" -c \''
        "import json, pathlib, subprocess; "
        "head = subprocess.check_output([\"git\", \"rev-parse\", \"HEAD\"], text=True).strip(); "
        "status = subprocess.check_output([\"git\", \"status\", \"--porcelain\"], text=True); "
        "sym = subprocess.run([\"git\", \"symbolic-ref\", \"-q\", \"HEAD\"], capture_output=True); "
        f"manifest = pathlib.Path({json.dumps(manifest_rel)}).read_text(encoding=\"utf-8\"); "
        "readme = pathlib.Path(\"README.md\").read_text(encoding=\"utf-8\"); "
        "print(json.dumps({"
        "\"head\": head, \"status\": status, \"detached\": sym.returncode != 0, "
        "\"manifest\": manifest, \"readme\": readme, "
        "\"untracked\": pathlib.Path(\"untracked.txt\").exists()}))' "
        f'> "{observation}" || exit 1\n{_emit(_passing_report(main_sha))}',
    )
    env = _base_env(tmp_path, repo, probe_stub)

    result = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(observation.read_text())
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

    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    run_files = sorted((bench_dir / "runs").glob("*.json"))
    assert len(run_files) == 1
    saved = json.loads(run_files[0].read_text(encoding="utf-8"))
    assert saved["status"] == "failed"
    assert "manifest-digest-mismatch" in saved["failure_reasons"]
    status_res = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=env, capture_output=True, text=True, check=False
    )
    assert status_res.returncode == 1, status_res.stderr
    status_payload = json.loads(status_res.stdout)
    assert status_payload == {
        "healthy": False,
        "reason": "latest-failed",
        "latest_status": "failed",
        "last_success_at_utc": None,
    }


def _assert_private_tree(bench_dir: Path) -> list[Path]:
    assert stat.S_IMODE(bench_dir.stat().st_mode) == 0o700
    runs_dir = bench_dir / "runs"
    assert stat.S_IMODE(runs_dir.stat().st_mode) == 0o700
    assert not list(bench_dir.rglob("*.tmp"))
    records = sorted(runs_dir.glob("*.json"))
    for path in records:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert "/" not in path.read_text(encoding="utf-8")
    latest = bench_dir / "latest.json"
    if latest.exists():
        assert stat.S_IMODE(latest.stat().st_mode) == 0o600
        assert "/" not in latest.read_text(encoding="utf-8")
    return records


@pytest.mark.parametrize("fault", [
    "bare", "skipped", "absent", "digest", "revision", "malformed", "nonzero",
    "totals", "reasons", "version", "source", "routing", "gate", "time", "duplicate",
])
def test_inconsistent_pass_preserves_last_success_and_recovers(tmp_path: Path, fault: str) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    stub = tmp_path / "child"
    env = _base_env(tmp_path, repo, stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"

    def check(now: str, body: str, healthy: bool) -> None:
        _write_stub_python(stub, body)
        env["ORCH_QA_BENCHMARK_NOW"] = f"2026-12-16T{now}Z"
        run = subprocess.run([SCRIPT_PATH, "run"], env=env, capture_output=True, text=True)
        status = subprocess.run([SCRIPT_PATH, "status"], env=env, capture_output=True, text=True)
        assert (run.returncode, status.returncode) == ((0, 0) if healthy else (1, 1)), status.stdout
        assert json.loads(run.stdout)["status"] == ("passed" if healthy else "failed")
        assert json.loads(status.stdout) == {
            "healthy": healthy, "reason": "ok" if healthy else "latest-failed",
            "latest_status": "passed" if healthy else "failed",
            "last_success_at_utc": env["ORCH_QA_BENCHMARK_NOW"] if healthy else "2026-12-16T12:00:00Z",
        }

    check("12:00:00", _emit(_passing_report(sha)), True)
    report = _passing_report(sha, "13:00:00")
    if fault == "bare":
        report = {"status": "passed"}
    elif fault == "skipped":
        report["controls"]["replay-truncated"] = "skipped"
        report["counts"].update(controls_passed=9, controls_skipped=1, outcome_replay_checks=3)
    elif fault == "absent":
        del report["controls"]["replay-overflow"]
    elif fault == "digest":
        report["digest_valid"] = False
    elif fault == "revision":
        report["revision"] = bytes(20).hex(":", 4)
    elif fault == "totals":
        report["counts"]["controls_passed"] = 9
    elif fault == "reasons":
        report["failure_reasons"] = ["benchmark-error"]
    elif fault == "version":
        report["schema_version"] = True
    elif fault == "source":
        report["source"] = "other"
    elif fault == "routing":
        report["routing_favors"] = "other"
    elif fault == "gate":
        report["gate_effect"] = "changed"
    elif fault == "time":
        del report["finished_at_utc"]
    body = "echo not-json" if fault == "malformed" else _emit(report)
    if fault == "duplicate":
        body = body.replace('"replay-truncated":', '"replay-truncated": "skipped", "replay-truncated":')
    check("13:00:00", body + ("\nexit 1" if fault == "nonzero" else ""), False)
    records = _assert_private_tree(bench_dir)
    assert len(records) == 2 and records[-1].stat().st_size < 512
    failure = json.loads(records[-1].read_text())
    assert failure == json.loads((bench_dir / "latest.json").read_text())
    assert failure["status"] == "failed" and failure["failure_reasons"]
    check("14:00:00", _emit(_passing_report(sha, "14:00:00")), True)


@pytest.mark.parametrize("fault", ["controls", "revision", "legacy"])
def test_status_rechecks_matching_latest_and_history(tmp_path: Path, fault: str) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    stub = tmp_path / "child"
    env = _base_env(tmp_path, repo, stub, ORCH_QA_BENCHMARK_NOW="2026-12-16T14:00:00Z")
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    for finished in ("12:00:00", "13:00:00"):
        _write_stub_python(stub, _emit(_passing_report(sha, finished)))
        subprocess.run([SCRIPT_PATH, "run"], env=env, capture_output=True, check=True)
    latest = bench_dir / "latest.json"
    record = json.loads(latest.read_text())
    if fault == "controls":
        record["controls"]["replay-truncated"] = "skipped"
    elif fault == "revision":
        record["revision"] = bytes(20).hex(":", 4)
    else:
        del record["checkout_revision"]
    for path in (latest, bench_dir / "runs" / record["sample_file"]):
        path.write_text(json.dumps(record))
    status = subprocess.run([SCRIPT_PATH, "status"], env=env, capture_output=True, text=True)
    assert status.returncode == 1, status.stdout
    payload = json.loads(status.stdout)
    assert payload["healthy"] is False
    assert payload["last_success_at_utc"] == "2026-12-16T12:00:00Z"


def test_two_passes_and_a_failure_leave_three_private_records(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    stub = _write_stub_python(tmp_path / "child", _emit(_passing_report(sha, "00:37:10")))
    env = _base_env(tmp_path, repo, stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"

    first = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    assert not (bench_dir / "pending.json").exists()
    assert len(_assert_private_tree(bench_dir)) == 1
    st1 = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T01:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert st1.returncode == 0, st1.stderr
    assert json.loads(st1.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T00:37:10Z",
    }

    _write_stub_python(stub, _emit(_passing_report(sha, "06:37:12")))
    second = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert second.returncode == 0, second.stderr
    assert len(_assert_private_tree(bench_dir)) == 2
    st2 = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T07:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert st2.returncode == 0, st2.stderr
    assert json.loads(st2.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:12Z",
    }

    failed = {
        "schema_version": 1, "source": "offline-control-suite", "status": "failed",
        "started_at_utc": "2026-12-16T12:37:00Z", "finished_at_utc": "2026-12-16T12:37:05Z",
        "failure_reasons": ["control-failed:synthetic-trial"],
    }
    _write_stub_python(stub, _emit(failed) + "\nexit 1")
    third = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert third.returncode == 1, third.stderr
    assert not (bench_dir / "pending.json").exists()
    records = _assert_private_tree(bench_dir)
    assert len(records) == 3
    parsed = [json.loads(p.read_text(encoding="utf-8")) for p in records]
    assert [r["status"] for r in parsed] == ["passed", "passed", "failed"]
    assert all("healthy" not in r for r in parsed)

    latest = json.loads((bench_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest["status"] == "failed"
    assert latest["failure_reasons"] == ["control-failed:synthetic-trial"]
    assert "healthy" not in latest

    st3 = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T12:40:00Z"),
        capture_output=True,
        text=True,
    )
    assert st3.returncode == 1, st3.stderr
    assert json.loads(st3.stdout) == {
        "healthy": False,
        "reason": "latest-failed",
        "latest_status": "failed",
        "last_success_at_utc": "2026-12-16T06:37:12Z",
    }


def test_timeout_and_unreadable_output_record_private_failures(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    hang_stub = _write_stub_python(tmp_path / "hang-python", "exec sleep 30")
    env = _base_env(tmp_path, repo, hang_stub, ORCH_QA_BENCHMARK_TIMEOUT="1s")
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"

    timed_out = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert timed_out.returncode == 124, timed_out.stderr
    assert not (bench_dir / "pending.json").exists()
    records = _assert_private_tree(bench_dir)
    assert len(records) == 1
    timeout_rec = json.loads((bench_dir / "latest.json").read_text(encoding="utf-8"))
    assert timeout_rec["schema_version"] == 1
    assert timeout_rec["status"] == "failed"
    assert "benchmark-timeout" in timeout_rec["failure_reasons"]

    bad_stub = _write_stub_python(tmp_path / "bad-python", 'printf "not-json /secret/path\\n"; exit 1')
    env_bad = dict(env, ORCH_QA_BENCHMARK_PYTHON=str(bad_stub))
    env_bad.pop("ORCH_QA_BENCHMARK_TIMEOUT", None)
    crashed = subprocess.run([str(SCRIPT_PATH), "run"], env=env_bad, capture_output=True, text=True)
    assert crashed.returncode == 1, crashed.stderr
    records = _assert_private_tree(bench_dir)
    assert len(records) == 2
    crash_rec = json.loads((bench_dir / "latest.json").read_text(encoding="utf-8"))
    assert crash_rec["schema_version"] == 1
    assert crash_rec["status"] == "failed"
    assert "benchmark-unreadable" in crash_rec["failure_reasons"]

    leaky_stub = _write_stub_python(
        tmp_path / "leaky-python",
        'printf \'{"status":"passed","note":"/Users/private/secret"}\\n\'',
    )
    env_leaky = dict(env_bad, ORCH_QA_BENCHMARK_PYTHON=str(leaky_stub))
    leaky = subprocess.run([str(SCRIPT_PATH), "run"], env=env_leaky, capture_output=True, text=True)
    assert leaky.returncode == 1, leaky.stderr
    assert "/Users/private" not in leaky.stdout
    records = _assert_private_tree(bench_dir)
    assert len(records) == 3
    leaky_rec = json.loads((bench_dir / "latest.json").read_text(encoding="utf-8"))
    assert leaky_rec["status"] == "failed"
    assert "benchmark-unsafe-output" in leaky_rec["failure_reasons"]

    st = subprocess.run([str(SCRIPT_PATH), "status"], env=env_leaky, capture_output=True, text=True)
    assert st.returncode == 1, st.stderr
    assert json.loads(st.stdout)["reason"] == "latest-failed"

    nonzero_pass_stub = _write_stub_python(
        tmp_path / "nonzero-pass-python",
        'printf \'{"schema_version":1,"status":"passed","finished_at_utc":"2026-12-16T12:00:00Z"}\\n\'; exit 1',
    )
    env_nonzero = dict(env_bad, ORCH_QA_BENCHMARK_PYTHON=str(nonzero_pass_stub))
    nonzero = subprocess.run([str(SCRIPT_PATH), "run"], env=env_nonzero, capture_output=True, text=True)
    assert nonzero.returncode == 1, nonzero.stderr
    records = _assert_private_tree(bench_dir)
    assert len(records) == 4
    nonzero_rec = json.loads((bench_dir / "latest.json").read_text(encoding="utf-8"))
    assert nonzero_rec["status"] == "failed"
    assert "benchmark-nonzero-exit" in nonzero_rec["failure_reasons"]


def _kill_run_and_child(proc: subprocess.Popen[str], child_pid: int | None) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
    if child_pid is not None:
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)


def test_interrupted_and_missing_runs_are_unhealthy(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    missing_state = tmp_path / "missing-state"
    missing_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "ORCH_STATE_DIR": str(missing_state),
    }
    empty_status = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=missing_env, capture_output=True, text=True
    )
    assert empty_status.returncode == 1, empty_status.stderr
    assert json.loads(empty_status.stdout) == {
        "healthy": False,
        "reason": "never-run",
        "latest_status": None,
        "last_success_at_utc": None,
    }
    assert not missing_state.exists()

    pass_stub = _write_stub_python(tmp_path / "pass-python", _emit(_passing_report(sha)))
    env = _base_env(tmp_path, repo, pass_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"

    ok_run = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert ok_run.returncode == 0, ok_run.stderr

    started_marker = tmp_path / "blocking-pid"
    block_stub = _write_stub_python(
        tmp_path / "block-python",
        f'printf "%s\\n" "$$" > "{started_marker}"\nexec sleep 30',
    )
    block_env = dict(env, ORCH_QA_BENCHMARK_PYTHON=str(block_stub))
    proc = subprocess.Popen(
        [str(SCRIPT_PATH), "run"],
        env=block_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if started_marker.exists() and started_marker.read_text(encoding="utf-8").strip():
                child_pid = int(started_marker.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.05)
        assert child_pid is not None, "blocking stub did not start"
        assert (bench_dir / "pending.json").is_file()
        assert stat.S_IMODE((bench_dir / "pending.json").stat().st_mode) == 0o600

        during = subprocess.run(
            [str(SCRIPT_PATH), "status"],
            env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z"),
            capture_output=True,
            text=True,
        )
        assert during.returncode == 0, during.stderr
        assert json.loads(during.stdout)["healthy"] is True

        _kill_run_and_child(proc, child_pid)
    finally:
        _kill_run_and_child(proc, child_pid)

    assert (bench_dir / "pending.json").is_file()
    interrupted = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert interrupted.returncode == 1, interrupted.stderr
    assert json.loads(interrupted.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T12:00:00Z",
    }

    recovered = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert recovered.returncode == 0, recovered.stderr
    assert not (bench_dir / "pending.json").exists()
    after_recover = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert after_recover.returncode == 0, after_recover.stderr
    assert json.loads(after_recover.stdout)["healthy"] is True

    (bench_dir / "latest.json").write_text("{corrupt\n", encoding="utf-8")
    corrupt_status = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert corrupt_status.returncode == 1, corrupt_status.stderr
    assert json.loads(corrupt_status.stdout)["healthy"] is False

    (bench_dir / "latest.json").unlink()
    missing_latest_status = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert missing_latest_status.returncode == 1, missing_latest_status.stderr
    assert json.loads(missing_latest_status.stdout)["healthy"] is False


def test_success_older_than_seven_hours_is_unhealthy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo), "12:00:00")
    pass_stub = _write_stub_python(tmp_path / "pass-python", _emit(report))
    env = _base_env(tmp_path, repo, pass_stub)
    run_res = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert run_res.returncode == 0, run_res.stderr

    fresh = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T18:59:59Z"),
        capture_output=True,
        text=True,
    )
    assert fresh.returncode == 0, fresh.stderr
    assert json.loads(fresh.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T12:00:00Z",
    }

    exact = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T19:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert exact.returncode == 1, exact.stderr
    assert json.loads(exact.stdout) == {
        "healthy": False,
        "reason": "stale",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T12:00:00Z",
    }

    stale = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T19:00:01Z"),
        capture_output=True,
        text=True,
    )
    assert stale.returncode == 1, stale.stderr
    assert json.loads(stale.stdout) == {
        "healthy": False,
        "reason": "stale",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T12:00:00Z",
    }


def test_history_keeps_120_newest_records(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo), "12:00:00")
    pass_stub = _write_stub_python(tmp_path / "pass-python", _emit(report))
    env = _base_env(tmp_path, repo, pass_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    runs_dir = bench_dir / "runs"
    runs_dir.mkdir(parents=True, mode=0o700)
    bench_dir.chmod(0o700)
    runs_dir.chmod(0o700)

    base_dt = datetime(2026, 12, 1, 0, 0, 0)
    seeded_names: list[str] = []
    for idx in range(125):
        dt = base_dt + timedelta(hours=idx)
        stamp = dt.strftime("%Y%m%dT%H%M%SZ")
        name = f"{stamp}-{idx:08d}-seed.json"
        seeded_names.append(name)
        record_path = runs_dir / name
        record_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "source": "offline-control-suite",
                    "status": "passed",
                    "finished_at_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "failure_reasons": [],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        record_path.chmod(0o600)

    run_res = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert run_res.returncode == 0, run_res.stderr

    kept = _assert_private_tree(bench_dir)
    kept_names = {p.name for p in kept}
    assert len(kept) == 120
    for dropped in seeded_names[:6]:
        assert dropped not in kept_names
    for retained in seeded_names[6:]:
        assert retained in kept_names
    newest_files = kept_names - set(seeded_names)
    assert len(newest_files) == 1
    newest_record = json.loads((runs_dir / next(iter(newest_files))).read_text(encoding="utf-8"))
    latest_record = json.loads((bench_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest_record == newest_record
    assert latest_record["finished_at_utc"] == "2026-12-16T12:00:00Z"


def test_setup_failure_and_checkout_interruption_invalidate_prior_pass(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo), "00:37:00")
    pass_stub = _write_stub_python(tmp_path / "pass-python", _emit(report))
    env = _base_env(tmp_path, repo, pass_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    status_env = dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T06:38:00Z")

    first = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    ok_status = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert ok_status.returncode == 0, ok_status.stderr
    assert json.loads(ok_status.stdout)["healthy"] is True

    missing_py_env = dict(env, ORCH_QA_BENCHMARK_PYTHON=str(tmp_path / "no-such-python"))
    bad_py = subprocess.run(
        [str(SCRIPT_PATH), "run"], env=missing_py_env, capture_output=True, text=True
    )
    assert bad_py.returncode == 1
    assert (bench_dir / "pending.json").is_file()
    st_bad_py = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert st_bad_py.returncode == 1, st_bad_py.stderr
    assert json.loads(st_bad_py.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T00:37:00Z",
    }
    assert len(list((bench_dir / "runs").glob("*.json"))) == 1

    recovered_1 = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert recovered_1.returncode == 0, recovered_1.stderr
    assert not (bench_dir / "pending.json").exists()

    subprocess.run(["git", "-C", str(repo), "branch", "-m", "main", "other"], check=True)
    try:
        missing_ref = subprocess.run(
            [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True
        )
        assert missing_ref.returncode == 1
        assert "refs/heads/main not found" in missing_ref.stderr
        assert (bench_dir / "pending.json").is_file()
        st_missing_ref = subprocess.run(
            [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
        )
        assert st_missing_ref.returncode == 1, st_missing_ref.stderr
        assert json.loads(st_missing_ref.stdout)["healthy"] is False
        assert json.loads(st_missing_ref.stdout)["reason"] == "interrupted"
    finally:
        subprocess.run(["git", "-C", str(repo), "branch", "-m", "other", "main"], check=True)

    recovered_2 = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert recovered_2.returncode == 0, recovered_2.stderr
    assert not (bench_dir / "pending.json").exists()

    real_git = shutil.which("git")
    assert real_git is not None
    shim_dir = tmp_path / "git-shim"
    shim_dir.mkdir()
    checkout_ready = tmp_path / "checkout-ready"
    git_shim = shim_dir / "git"
    git_shim.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        "if 'checkout' in sys.argv[1:]:\n"
        f"    pathlib.Path({str(checkout_ready)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "    time.sleep(30)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    git_shim.chmod(0o755)
    shim_env = dict(env, PATH=f"{shim_dir}:{env['PATH']}")

    proc = subprocess.Popen(
        [str(SCRIPT_PATH), "run"],
        env=shim_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if checkout_ready.exists() and checkout_ready.read_text(encoding="utf-8").strip():
                child_pid = int(checkout_ready.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.05)
        assert child_pid is not None, "git checkout shim did not pause"
        assert (bench_dir / "pending.json").is_file()

        during_status = subprocess.run(
            [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
        )
        assert during_status.returncode == 0, during_status.stderr
        assert json.loads(during_status.stdout)["healthy"] is True

        competing = subprocess.run(
            [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True
        )
        assert competing.returncode == 0, competing.stderr
        assert competing.stdout.strip() == "skipped: run in progress"

        _kill_run_and_child(proc, child_pid)
    finally:
        _kill_run_and_child(proc, child_pid)

    assert (bench_dir / "pending.json").is_file()
    after_kill = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert after_kill.returncode == 1, after_kill.stderr
    assert json.loads(after_kill.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T00:37:00Z",
    }

    recovered_3 = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert recovered_3.returncode == 0, recovered_3.stderr
    final_status = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert final_status.returncode == 0, final_status.stderr
    assert json.loads(final_status.stdout)["healthy"] is True


def test_missing_latest_run_record_is_unhealthy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    stub = _write_stub_python(tmp_path / "child", _emit(_passing_report(sha, "00:37:02")))
    env = _base_env(tmp_path, repo, stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"

    subprocess.run([SCRIPT_PATH, "run"], env=env, capture_output=True, check=True)
    _write_stub_python(stub, _emit(_passing_report(sha, "06:37:02")))
    subprocess.run([SCRIPT_PATH, "run"], env=env, capture_output=True, check=True)

    status_0800 = dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T08:00:00Z")
    intact = subprocess.run([str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True)
    assert intact.returncode == 0, intact.stderr
    assert json.loads(intact.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:02Z",
    }

    run_files = sorted((bench_dir / "runs").glob("*.json"))
    assert len(run_files) == 2
    run_files[1].unlink()

    missing_latest = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True
    )
    assert missing_latest.returncode == 1, missing_latest.stderr
    assert json.loads(missing_latest.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T00:37:02Z",
    }

    missing_latest_early = subprocess.run(
        [str(SCRIPT_PATH), "status"],
        env=dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T07:00:00Z"),
        capture_output=True,
        text=True,
    )
    assert missing_latest_early.returncode == 1, missing_latest_early.stderr
    assert json.loads(missing_latest_early.stdout)["healthy"] is False

    assert subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True).returncode == 0
    run_files = sorted((bench_dir / "runs").glob("*.json"))
    assert len(run_files) == 2
    run_files[0].unlink()
    older_removed = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True
    )
    assert older_removed.returncode == 0, older_removed.stderr
    assert json.loads(older_removed.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:02Z",
    }

    run_files[1].write_text("{corrupt\n", encoding="utf-8")
    corrupt_latest = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True
    )
    assert corrupt_latest.returncode == 1, corrupt_latest.stderr
    assert json.loads(corrupt_latest.stdout)["healthy"] is False


def test_status_reader_does_not_mask_orphaned_run_or_block_recovery(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo))
    invocations = tmp_path / "invocations.log"
    pass_stub = _write_stub_python(
        tmp_path / "pass-python",
        f'printf "ran\\n" >> "{invocations}"\n{_emit(report)}',
    )
    env = _base_env(tmp_path, repo, pass_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"

    assert subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True).returncode == 0

    started_marker = tmp_path / "blocking-pid"
    block_stub = _write_stub_python(
        tmp_path / "block-python",
        f'printf "%s\\n" "$$" > "{started_marker}"\nexec sleep 30',
    )
    proc = subprocess.Popen(
        [str(SCRIPT_PATH), "run"],
        env=dict(env, ORCH_QA_BENCHMARK_PYTHON=str(block_stub)),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if started_marker.exists() and started_marker.read_text(encoding="utf-8").strip():
                child_pid = int(started_marker.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.05)
        assert child_pid is not None
        _kill_run_and_child(proc, child_pid)
    finally:
        _kill_run_and_child(proc, child_pid)

    assert (bench_dir / "pending.json").is_file()

    real_python3 = shutil.which("python3")
    assert real_python3 is not None
    shim_dir = tmp_path / "py-shim"
    shim_dir.mkdir()
    paused_marker = tmp_path / "reader-paused"
    release_marker = tmp_path / "reader-release"
    py_shim = shim_dir / "python3"
    py_shim.write_text(
        f"#!{real_python3}\n"
        "import fcntl, os, pathlib, sys, time\n"
        f"paused = pathlib.Path({str(paused_marker)!r})\n"
        f"release = pathlib.Path({str(release_marker)!r})\n"
        "argv = sys.argv[1:]\n"
        "if len(argv) >= 3 and argv[0] == '-I' and argv[1] == '-' and argv[2] == 'status':\n"
        "    code = sys.stdin.read()\n"
        "    real_flock = fcntl.flock\n"
        "    real_fcntl = fcntl.fcntl\n"
        "    def hooked_flock(fd, op):\n"
        "        if op == fcntl.LOCK_UN:\n"
        "            paused.write_text('flock', encoding='utf-8')\n"
        "            while not release.exists():\n"
        "                time.sleep(0.02)\n"
        "        return real_flock(fd, op)\n"
        "    def hooked_fcntl(fd, cmd, *args):\n"
        "        res = real_fcntl(fd, cmd, *args)\n"
        "        if cmd == fcntl.F_GETLK:\n"
        "            paused.write_text('getlk', encoding='utf-8')\n"
        "            while not release.exists():\n"
        "                time.sleep(0.02)\n"
        "        return res\n"
        "    fcntl.flock = hooked_flock\n"
        "    fcntl.fcntl = hooked_fcntl\n"
        "    sys.argv = ['-', *argv[2:]]\n"
        "    ns = {'__name__': '__main__'}\n"
        "    exec(compile(code, '<status-helper>', 'exec'), ns)\n"
        "else:\n"
        f"    os.execv({real_python3!r}, [{real_python3!r}, *argv])\n",
        encoding="utf-8",
    )
    py_shim.chmod(0o755)

    paused_status_env = dict(
        env,
        PATH=f"{shim_dir}:{env['PATH']}",
        ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z",
    )
    normal_status_env = dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T13:00:00Z")

    reader_1 = subprocess.Popen(
        [str(SCRIPT_PATH), "status"],
        env=paused_status_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not paused_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert paused_marker.exists(), "first status reader did not reach lock probe"

        reader_2 = subprocess.run(
            [str(SCRIPT_PATH), "status"], env=normal_status_env, capture_output=True, text=True
        )
        assert reader_2.returncode == 1, reader_2.stderr
        assert json.loads(reader_2.stdout) == {
            "healthy": False,
            "reason": "interrupted",
            "latest_status": "passed",
            "last_success_at_utc": "2026-12-16T12:00:00Z",
        }

        recovery = subprocess.run(
            [str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True
        )
        assert recovery.returncode == 0, recovery.stderr
        assert recovery.stdout.strip() != "skipped: run in progress"
        assert json.loads(recovery.stdout)["status"] == "passed"
        assert len(invocations.read_text(encoding="utf-8").splitlines()) == 2
        assert not (bench_dir / "pending.json").exists()

        release_marker.write_text("go\n", encoding="utf-8")
        r1_out, r1_err = reader_1.communicate(timeout=10)
        assert reader_1.returncode == 1, r1_err
        assert json.loads(r1_out)["reason"] == "interrupted"
    finally:
        release_marker.write_text("go\n", encoding="utf-8")
        if reader_1.poll() is None:
            reader_1.kill()
            reader_1.wait(timeout=5)

    after_recovery = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=normal_status_env, capture_output=True, text=True
    )
    assert after_recovery.returncode == 0, after_recovery.stderr
    assert json.loads(after_recovery.stdout)["healthy"] is True


def _probe_posix_lock_fd(fd: int) -> tuple[int, int]:
    if sys.platform == "darwin" or sys.platform.startswith(("freebsd", "openbsd", "netbsd")):
        fmt = "qqihh"
        req = struct.pack(fmt, 0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET)
        res = fcntl.fcntl(fd, fcntl.F_GETLK, req)
        _, _, l_pid, l_type, _ = struct.unpack(fmt, res)
    else:
        fmt = "hhqqi0q"
        req = struct.pack(fmt, fcntl.F_RDLCK, os.SEEK_SET, 0, 0, 0)
        res = fcntl.fcntl(fd, fcntl.F_GETLK, req)
        l_type, _, _, _, l_pid = struct.unpack(fmt, res)
    return l_type, l_pid


def _probe_posix_lock(lock_path: Path) -> tuple[int, int]:
    fd = os.open(str(lock_path), os.O_RDONLY)
    try:
        return _probe_posix_lock_fd(fd)
    finally:
        os.close(fd)


def test_kill_after_writer_lock_before_second_entry_setup_is_interrupted(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo), "06:37:00")
    slow_pass_stub = _write_stub_python(tmp_path / "pass-python", f"sleep 0.25\n{_emit(report)}")
    env = _base_env(tmp_path, repo, slow_pass_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    writer_lock = bench_dir / "writer.lock"
    status_env = dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T08:00:00Z")

    first = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    initial = subprocess.run([str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True)
    assert initial.returncode == 0, initial.stderr
    assert json.loads(initial.stdout)["healthy"] is True

    real_dirname = shutil.which("dirname")
    assert real_dirname is not None
    shim_dir = tmp_path / "dirname-shim"
    shim_dir.mkdir()
    paused_marker = tmp_path / "dirname-paused"
    dirname_shim = shim_dir / "dirname"
    dirname_shim.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, os, pathlib, struct, sys, time\n"
        f"lock_path = pathlib.Path({str(writer_lock)!r})\n"
        f"marker = pathlib.Path({str(paused_marker)!r})\n"
        "locked = False\n"
        "if lock_path.is_file():\n"
        "    fd = os.open(str(lock_path), os.O_RDONLY)\n"
        "    try:\n"
        "        if sys.platform == 'darwin' or sys.platform.startswith(('freebsd', 'openbsd', 'netbsd')):\n"
        "            fmt = 'qqihh'\n"
        "            res = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(fmt, 0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET))\n"
        "            locked = struct.unpack(fmt, res)[3] != fcntl.F_UNLCK\n"
        "        else:\n"
        "            fmt = 'hhqqi0q'\n"
        "            res = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(fmt, fcntl.F_RDLCK, os.SEEK_SET, 0, 0, 0))\n"
        "            locked = struct.unpack(fmt, res)[0] != fcntl.F_UNLCK\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "if locked and not marker.exists():\n"
        "    marker.write_text(str(os.getpid()), encoding='utf-8')\n"
        "    time.sleep(30)\n"
        f"os.execv({real_dirname!r}, [{real_dirname!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    dirname_shim.chmod(0o755)
    shim_env = dict(env, PATH=f"{shim_dir}:{env['PATH']}")

    proc = subprocess.Popen(
        [str(SCRIPT_PATH), "run"],
        env=shim_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if paused_marker.exists() and paused_marker.read_text(encoding="utf-8").strip():
                child_pid = int(paused_marker.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.02)
        assert child_pid is not None, "dirname shim did not pause on second shell entry"
        assert (bench_dir / "pending.json").is_file()
        assert stat.S_IMODE((bench_dir / "pending.json").stat().st_mode) == 0o600

        during = subprocess.run([str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True)
        assert during.returncode == 0, during.stderr
        assert json.loads(during.stdout)["healthy"] is True

        _kill_run_and_child(proc, child_pid)
    finally:
        _kill_run_and_child(proc, child_pid)

    assert (bench_dir / "pending.json").is_file()
    after_dirname_kill = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert after_dirname_kill.returncode == 1, after_dirname_kill.stderr
    assert json.loads(after_dirname_kill.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:00Z",
    }

    writer_lock_fd = os.open(str(writer_lock), os.O_RDONLY)
    try:
        for _ in range(8):
            recovered = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
            assert recovered.returncode == 0, recovered.stderr
            assert not (bench_dir / "pending.json").exists()
            assert not list(bench_dir.glob(".pending.json.*.tmp"))

            run_proc = subprocess.Popen(
                [str(SCRIPT_PATH), "run"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                locked_by_wrapper = False
                while time.monotonic() < deadline:
                    l_type, l_pid = _probe_posix_lock_fd(writer_lock_fd)
                    if l_type != fcntl.F_UNLCK and l_pid == run_proc.pid:
                        locked_by_wrapper = True
                        break
                assert locked_by_wrapper, "writer.lock did not name wrapper PID"
                os.killpg(run_proc.pid, signal.SIGSTOP)
                _, stop_status = os.waitpid(run_proc.pid, os.WUNTRACED)
                assert os.WIFSTOPPED(stop_status)
                os.killpg(run_proc.pid, signal.SIGKILL)
                run_proc.wait(timeout=5)
            finally:
                if run_proc.poll() is None:
                    try:
                        os.killpg(run_proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    run_proc.wait(timeout=5)

            l_type_after, _ = _probe_posix_lock_fd(writer_lock_fd)
            assert l_type_after == fcntl.F_UNLCK
            assert (bench_dir / "pending.json").is_file()
            assert not list(bench_dir.glob(".pending.json.*.tmp"))
            after_race_kill = subprocess.run(
                [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
            )
            assert after_race_kill.returncode == 1, after_race_kill.stderr
            assert json.loads(after_race_kill.stdout) == {
                "healthy": False,
                "reason": "interrupted",
                "latest_status": "passed",
                "last_success_at_utc": "2026-12-16T06:37:00Z",
            }
    finally:
        os.close(writer_lock_fd)


def test_orphaned_pending_tmp_is_interrupted_and_recovers(tmp_path: Path) -> None:
    if shutil.which("flock") is None and shutil.which("perl") is None:
        pytest.skip("requires flock(1) or perl for advisory locking")

    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo), "06:37:00")
    pass_stub = _write_stub_python(tmp_path / "pass-python", _emit(report))
    env = _base_env(tmp_path, repo, pass_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    status_env = dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T08:00:00Z")

    first = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr

    orphan_tmp = bench_dir / ".pending.json.orphaned.tmp"
    orphan_tmp.write_text(
        '{"revision":null,"schema_version":1,"source":"offline-control-suite",'
        '"started_at_utc":"2026-12-16T07:59:00Z","status":"pending"}\n',
        encoding="utf-8",
    )
    orphan_tmp.chmod(0o600)

    orphaned = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert orphaned.returncode == 1, orphaned.stderr
    assert json.loads(orphaned.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:00Z",
    }

    started_marker = tmp_path / "blocking-pid"
    block_stub = _write_stub_python(
        tmp_path / "block-python",
        f'printf "%s\\n" "$$" > "{started_marker}"\nexec sleep 30',
    )
    block_env = dict(env, ORCH_QA_BENCHMARK_PYTHON=str(block_stub))
    proc = subprocess.Popen(
        [str(SCRIPT_PATH), "run"],
        env=block_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if started_marker.exists() and started_marker.read_text(encoding="utf-8").strip():
                child_pid = int(started_marker.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.05)
        assert child_pid is not None
        active = subprocess.run(
            [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
        )
        assert active.returncode == 0, active.stderr
        assert json.loads(active.stdout) == {
            "healthy": True,
            "reason": "ok",
            "latest_status": "passed",
            "last_success_at_utc": "2026-12-16T06:37:00Z",
        }
        _kill_run_and_child(proc, child_pid)
    finally:
        _kill_run_and_child(proc, child_pid)

    recovered = subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True)
    assert recovered.returncode == 0, recovered.stderr
    assert not (bench_dir / "pending.json").exists()
    assert not list(bench_dir.glob(".pending.json.*.tmp"))
    healthy = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_env, capture_output=True, text=True
    )
    assert healthy.returncode == 0, healthy.stderr
    assert json.loads(healthy.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:00Z",
    }


def test_deleting_newer_identical_payload_run_is_unhealthy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    report = _passing_report(_init_repo(repo), "06:37:02")
    identical_stub = _write_stub_python(tmp_path / "pass-python", _emit(report))
    env = _base_env(tmp_path, repo, identical_stub)
    bench_dir = Path(env["ORCH_STATE_DIR"]) / "qa-benchmark"
    status_0800 = dict(env, ORCH_QA_BENCHMARK_NOW="2026-12-16T08:00:00Z")

    assert subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True).returncode == 0
    assert subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True).returncode == 0

    run_files = sorted((bench_dir / "runs").glob("*.json"))
    assert len(run_files) == 2
    assert "-00000000-" in run_files[0].name
    assert "-00000001-" in run_files[1].name

    intact = subprocess.run([str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True)
    assert intact.returncode == 0, intact.stderr
    assert json.loads(intact.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:02Z",
    }

    run_files[1].unlink()
    missing_newer = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True
    )
    assert missing_newer.returncode == 1, missing_newer.stderr
    assert json.loads(missing_newer.stdout) == {
        "healthy": False,
        "reason": "interrupted",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:02Z",
    }

    assert subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True).returncode == 0
    run_files = sorted((bench_dir / "runs").glob("*.json"))
    assert len(run_files) == 2
    run_files[0].unlink()
    older_removed = subprocess.run(
        [str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True
    )
    assert older_removed.returncode == 0, older_removed.stderr
    assert json.loads(older_removed.stdout) == {
        "healthy": True,
        "reason": "ok",
        "latest_status": "passed",
        "last_success_at_utc": "2026-12-16T06:37:02Z",
    }

    assert subprocess.run([str(SCRIPT_PATH), "run"], env=env, capture_output=True, text=True).returncode == 0
    run_files = sorted((bench_dir / "runs").glob("*.json"))
    assert len(run_files) == 2
    run_files[1].write_text(run_files[0].read_text(encoding="utf-8"), encoding="utf-8")
    swapped = subprocess.run([str(SCRIPT_PATH), "status"], env=status_0800, capture_output=True, text=True)
    assert swapped.returncode == 1, swapped.stderr
    assert json.loads(swapped.stdout)["reason"] == "interrupted"
