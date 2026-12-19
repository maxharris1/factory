from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_capabilities as caps, qa_evidence, qa_fixture_db, qa_storage, qa_trial_readiness
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.harnesses.gemini import AUTH_OVERRIDES
from lib.qa_observations import ProbeJob
from lib.qa_runners import Lane, LaunchFailed, RunnerOutage, gemini_trial, registered
from lib.qa_runners.gemini_trial import (
    ENV_ALLOWLIST,
    NEON_LOW,
    ArmOutcome,
    GeminiTrialRunner,
    Invocation,
    LocalProcessTransport,
    PollResult,
    PollState,
    TrialWorkspace,
    WorkerHandle,
    build_invocation,
    run_arm,
    stop_profile,
    stop_runtime,
    teardown_refusal,
)
from scripts import qa_dashboard_reset, qa_gemini_stop_check as stop_check, qa_provider_trial

PYTHON = sys.executable
GIT = shutil.which("git") or "/usr/bin/git"
BLIND_BRIEF = "Verify ticket #4 on the isolated dashboard without touching production state.\n"
_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [GIT, "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        env=_GIT_ENV,
    )
    return proc.stdout.strip()


def _chmod_tree(root: Path, *, writable: bool) -> None:
    if not root.exists():
        return
    if writable:
        for dirpath, _, filenames in os.walk(root):
            d = Path(dirpath)
            os.chmod(d, stat.S_IMODE(d.stat().st_mode) | 0o700)
            for name in filenames:
                f = d / name
                if not f.is_symlink():
                    os.chmod(f, stat.S_IMODE(f.stat().st_mode) | 0o600)
    else:
        for dirpath, _, filenames in os.walk(root, topdown=False):
            d = Path(dirpath)
            for name in filenames:
                f = d / name
                if not f.is_symlink():
                    os.chmod(f, stat.S_IMODE(f.stat().st_mode) & ~0o222)
            os.chmod(d, stat.S_IMODE(d.stat().st_mode) & ~0o222)


def _make_readonly_checkout(tmp_path: Path, cleanup: list[Path]) -> tuple[Path, str]:
    origin = tmp_path / "origin-repo"
    origin.mkdir()
    _git(origin, "init")
    (origin / "app.txt").write_text("seeded\n", encoding="utf-8")
    _git(origin, "add", "app.txt")
    _git(origin, "commit", "-m", "initial")
    revision = _git(origin, "rev-parse", "HEAD")

    checkout = tmp_path / "checkout"
    subprocess.run(
        [GIT, "clone", str(origin), str(checkout)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        env=_GIT_ENV,
    )
    cleanup.append(checkout)
    _chmod_tree(checkout, writable=False)
    return checkout, revision


def _write_browser(path: Path, *, exit_code: int = 0, executable: bool = True) -> Path:
    path.write_text(f"#!/bin/sh\necho 'stand-in-browser 1.0'\nexit {exit_code}\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def _write_stand_in_client(
    path: Path,
    record_path: Path,
    *,
    reported_model: str | None = NEON_LOW,
    extra_code: str = "",
) -> Path:
    init_event = (
        json.dumps({"event": "init", "init": {"model": reported_model}}) if reported_model is not None else None
    )
    result_event = json.dumps({"event": "result", "result": {"status": "SUCCESS"}})
    script = (
        f"#!{PYTHON}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "home = Path(os.environ['HOME'])\n"
        "record = {\n"
        "    'argv': sys.argv,\n"
        "    'cwd': os.getcwd(),\n"
        "    'env': dict(os.environ),\n"
        "    'isatty_0': os.isatty(0),\n"
        "    'stdin': sys.stdin.buffer.read().decode('utf-8'),\n"
        "    'home_entries': sorted(p.name for p in home.iterdir()) if home.exists() else None,\n"
        "    'brief_exists': Path(os.environ['QA_BRIEF']).is_file(),\n"
        "    'evidence_exists': Path(os.environ['QA_EVIDENCE_DIR']).is_dir(),\n"
        "}\n"
        f"{extra_code}"
        f"Path({str(record_path)!r}).write_text(json.dumps(record), encoding='utf-8')\n"
    )
    if init_event is not None:
        script += f"print({init_event!r}, flush=True)\n"
    script += f"print({result_event!r}, flush=True)\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _lane(model: str | None = NEON_LOW) -> Lane:
    return Lane(
        lane_id="qa-neon-1",
        brief=BLIND_BRIEF,
        repo="maxharris1/factory",
        base_ref="main",
        environment_name="qa-trial-local",
        model=model,
    )


@pytest.fixture
def trial_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("ORCH_DB", "ORCH_STATE_DIR", "ORCH_POLL_LOG", "GEMINI_CLI_HOME", *AUTH_OVERRIDES):
        monkeypatch.delenv(name, raising=False)
    dev_home = tmp_path / "dev-home"
    dev_home.mkdir()
    monkeypatch.setenv("HOME", str(dev_home))

    cleanup: list[Path] = []
    checkout, revision = _make_readonly_checkout(tmp_path, cleanup)
    browser = _write_browser(tmp_path / "stand-in-browser")
    record_path = tmp_path / "client-record.json"
    client = _write_stand_in_client(tmp_path / "stand-in-agy", record_path)

    fixture_env = {"HOME": str(dev_home)}
    handle = qa_dashboard_reset.seed(tmp_path / "fixture-lane", "dashboard", "run-1", fixture_env)
    ws = TrialWorkspace(
        worker_root=tmp_path / "worker",
        checkout=checkout,
        revision=revision,
        client=client,
        browser=browser,
        reset_fixture=lambda: qa_dashboard_reset.reset(handle, fixture_env),
        origin="http://127.0.0.1:8787/",
    )
    caller_env = {
        "HOME": str(dev_home),
        "GEMINI_CLI_HOME": str(dev_home / ".gemini-cli"),
        "ORCH_DB": str(tmp_path / "prod-state" / "orch.db"),
        **{name: f"leak-{name}" for name in AUTH_OVERRIDES},
    }

    try:
        yield {
            "tmp_path": tmp_path,
            "dev_home": dev_home,
            "ws": ws,
            "handle": handle,
            "fixture_env": fixture_env,
            "caller_env": caller_env,
            "record_path": record_path,
        }
    finally:
        for path in cleanup:
            _chmod_tree(path, writable=True)


def test_neon_1_stand_in_receives_pinned_noninteractive_invocation(trial_env: dict[str, object]) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    handle: qa_fixture_db.LaneHandle = trial_env["handle"]
    caller_env: dict[str, str] = trial_env["caller_env"]
    dev_home: Path = trial_env["dev_home"]
    record_path: Path = trial_env["record_path"]

    with sqlite3.connect(handle.db) as conn:
        conn.execute("UPDATE feeder_items SET title = 'mutated-before-run' WHERE issue = '4'")
    conn.close()

    result = run_arm(ws, _lane(), environ=caller_env)

    assert (result.refusals, result.returncode, result.reported_model) == ((), 0, NEON_LOW)
    assert result.stream_path == ws.evidence / "stream.jsonl"
    record = json.loads(record_path.read_text(encoding="utf-8"))

    argv: list[str] = record["argv"]
    assert argv[0] == str(ws.client)
    assert argv[1] == "-p"
    assert str(ws.worker_root / "brief.md") in argv[2]
    assert argv[3:] == ["--model", NEON_LOW, "--output-format", "stream-json", "--dangerously-skip-permissions"]
    assert not any(arg == "--effort" or arg.startswith("--effort=") for arg in argv)

    assert Path(record["cwd"]).resolve() == ws.checkout.resolve()
    assert record["stdin"] == BLIND_BRIEF
    assert record["isatty_0"] is False
    assert record["home_entries"] == []

    child_env: dict[str, str] = record["env"]
    assert set(build_invocation(ws, _lane()).env) == ENV_ALLOWLIST
    runtime_injected = set(
        subprocess.check_output(
            [PYTHON, "-c", "import os; print('\\n'.join(os.environ))"],
            env={"PATH": "/usr/bin:/bin"},
            text=True,
        ).splitlines()
    ) - {"PATH"}
    assert set(child_env) - runtime_injected == ENV_ALLOWLIST
    assert child_env["PATH"] == "/usr/bin:/bin"
    assert child_env["HOME"] == str(ws.home)
    assert child_env["HOME"] != str(dev_home)
    assert all(Path(child_env[k]).is_relative_to(ws.home) for k in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"))
    assert (child_env["TERM"], child_env["CI"], child_env["NO_COLOR"]) == ("dumb", "1", "1")
    assert child_env["QA_BRIEF"] == str(ws.worker_root / "brief.md")
    assert child_env["QA_EVIDENCE_DIR"] == str(ws.evidence)
    assert child_env["QA_BROWSER"] == str(ws.browser)

    for forbidden in (*AUTH_OVERRIDES, "GEMINI_CLI_HOME", "ORCH_DB"):
        assert forbidden not in child_env
    assert all(str(dev_home) not in value for value in child_env.values())
    assert qa_fixture_db.rows(
        handle,
        "feeder_items",
        columns=["title"],
        where={"repo": "maxharris1/factory", "issue": "4"},
        env=trial_env["fixture_env"],
    ) == [{"title": "Show the live run on the ticket page"}]
    assert "gemini" not in registered()


RefusalSetup = Callable[[dict[str, object]], tuple[TrialWorkspace, Lane, dict[str, str]]]


def _break_fixture_reset(ctx: dict[str, object]) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    baseline, _ = qa_fixture_db._baseline(ctx["handle"])
    baseline.unlink()
    return ctx["ws"], _lane(), ctx["caller_env"]


def _dirty_checkout(ctx: dict[str, object]) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    ws: TrialWorkspace = ctx["ws"]
    _chmod_tree(ws.checkout, writable=True)
    (ws.checkout / "app.txt").write_text("dirty\n", encoding="utf-8")
    _chmod_tree(ws.checkout, writable=False)
    return ws, _lane(), ctx["caller_env"]


def _populate_home(ctx: dict[str, object], subdir: str) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    ws: TrialWorkspace = ctx["ws"]
    (ws.home / subdir).mkdir(parents=True)
    return ws, _lane(), ctx["caller_env"]


def _make_writable(ctx: dict[str, object], target: Path) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    mode = 0o755 if target.is_dir() else 0o644
    os.chmod(target, mode)
    return ctx["ws"], _lane(), ctx["caller_env"]


def _add_committed_entry(ctx: dict[str, object], setup_fn: Callable[[Path], None]) -> TrialWorkspace:
    ws: TrialWorkspace = ctx["ws"]
    _chmod_tree(ws.checkout, writable=True)
    setup_fn(ws.checkout)
    _git(ws.checkout, "add", "-A")
    _git(ws.checkout, "commit", "-m", "add entry")
    revision = _git(ws.checkout, "rev-parse", "HEAD")
    _chmod_tree(ws.checkout, writable=False)
    return replace(ws, revision=revision)


def _writable_nested_dir(ctx: dict[str, object]) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    def _create(checkout: Path) -> None:
        (checkout / "sub").mkdir()
        (checkout / "sub" / "nested.txt").write_text("nested\n", encoding="utf-8")

    ws = _add_committed_entry(ctx, _create)
    os.chmod(ws.checkout / "sub", 0o755)
    return ws, _lane(), ctx["caller_env"]


def _symlink_escaping_checkout(ctx: dict[str, object]) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    outside = ctx["tmp_path"] / "outside-target.txt"
    outside.write_text("outside\n", encoding="utf-8")
    ws = _add_committed_entry(ctx, lambda checkout: (checkout / "escape.txt").symlink_to(outside))
    return ws, _lane(), ctx["caller_env"]


def _symlink_evidence(ctx: dict[str, object], target: Path) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    ws: TrialWorkspace = ctx["ws"]
    target.mkdir(parents=True, exist_ok=True)
    ws.worker_root.mkdir(parents=True, exist_ok=True)
    ws.evidence.symlink_to(target, target_is_directory=True)
    return ws, _lane(), ctx["caller_env"]


def _symlink_brief(ctx: dict[str, object], target: Path) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    ws: TrialWorkspace = ctx["ws"]
    target.parent.mkdir(parents=True, exist_ok=True)
    ws.worker_root.mkdir(parents=True, exist_ok=True)
    (ws.worker_root / "brief.md").symlink_to(target)
    return ws, _lane(), ctx["caller_env"]


def _symlink_stream(ctx: dict[str, object], target: Path) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    ws: TrialWorkspace = ctx["ws"]
    target.parent.mkdir(parents=True, exist_ok=True)
    ws.evidence.mkdir(parents=True, exist_ok=True)
    (ws.evidence / "stream.jsonl").symlink_to(target)
    return ws, _lane(), ctx["caller_env"]


def _symlink_worker_root(ctx: dict[str, object]) -> tuple[TrialWorkspace, Lane, dict[str, str]]:
    ws: TrialWorkspace = ctx["ws"]
    outside = ctx["tmp_path"] / "outside-worker"
    outside.mkdir(parents=True, exist_ok=True)
    ws.worker_root.symlink_to(outside, target_is_directory=True)
    return ws, _lane(), ctx["caller_env"]


REFUSAL_CASES: list[tuple[str, RefusalSetup, str]] = [
    ("model-none", lambda c: (c["ws"], _lane(None), c["caller_env"]), "unsupported-model"),
    ("model-neon", lambda c: (c["ws"], _lane("gemini-4-neon"), c["caller_env"]), "unsupported-model"),
    ("model-neon-high", lambda c: (c["ws"], _lane("gemini-4-neon-high"), c["caller_env"]), "unsupported-model"),
    ("browser-missing", lambda c: (replace(c["ws"], browser=c["tmp_path"] / "missing"), _lane(), c["caller_env"]), "browser-absent"),
    (
        "browser-non-executable",
        lambda c: (replace(c["ws"], browser=_write_browser(c["tmp_path"] / "noexec", executable=False)), _lane(), c["caller_env"]),
        "browser-absent",
    ),
    (
        "browser-version-fails",
        lambda c: (replace(c["ws"], browser=_write_browser(c["tmp_path"] / "failb", exit_code=1)), _lane(), c["caller_env"]),
        "browser-absent",
    ),
    ("fixture-reset-failed", _break_fixture_reset, "fixture-reset-failed"),
    ("worker-under-dev-home", lambda c: (replace(c["ws"], worker_root=c["dev_home"] / "worker"), _lane(), c["caller_env"]), "isolation-missing"),
    (
        "worker-under-env-home",
        lambda c: (replace(c["ws"], worker_root=c["tmp_path"] / "alt-home" / "worker"), _lane(), {**c["caller_env"], "HOME": str(c["tmp_path"] / "alt-home")}),
        "isolation-missing",
    ),
    ("home-has-gemini", lambda c: _populate_home(c, ".gemini"), "isolation-missing"),
    ("home-has-config", lambda c: _populate_home(c, ".config"), "isolation-missing"),
    ("worker-under-orch-db", lambda c: (replace(c["ws"], worker_root=c["tmp_path"] / "prod-state" / "worker"), _lane(), c["caller_env"]), "isolation-missing"),
    ("worker-root-symlink", _symlink_worker_root, "isolation-missing"),
    ("worker-root-dotdot", lambda c: (replace(c["ws"], worker_root=c["tmp_path"] / "sub" / ".." / "worker"), _lane(), c["caller_env"]), "isolation-missing"),
    ("evidence-symlink-outside", lambda c: _symlink_evidence(c, c["tmp_path"] / "outside-evidence"), "isolation-missing"),
    ("brief-symlink-to-prod", lambda c: _symlink_brief(c, Path(c["caller_env"]["ORCH_DB"]).parent / "brief.md"), "isolation-missing"),
    ("stream-symlink-to-prod", lambda c: _symlink_stream(c, Path(c["caller_env"]["ORCH_DB"]).parent / "stream.jsonl"), "isolation-missing"),
    ("checkout-writable", lambda c: _make_writable(c, c["ws"].checkout), "isolation-missing"),
    ("checkout-writable-file", lambda c: _make_writable(c, c["ws"].checkout / "app.txt"), "isolation-missing"),
    ("checkout-writable-nested-dir", _writable_nested_dir, "isolation-missing"),
    ("checkout-git-writable", lambda c: _make_writable(c, c["ws"].checkout / ".git"), "isolation-missing"),
    ("checkout-git-descendant-writable", lambda c: _make_writable(c, c["ws"].checkout / ".git" / "HEAD"), "isolation-missing"),
    ("checkout-symlink-outside", _symlink_escaping_checkout, "isolation-missing"),
    ("checkout-wrong-revision", lambda c: (replace(c["ws"], revision="0" * 40), _lane(), c["caller_env"]), "isolation-missing"),
    ("checkout-dirty", _dirty_checkout, "isolation-missing"),
]


@pytest.mark.parametrize(("name", "setup", "expected_code"), REFUSAL_CASES, ids=[c[0] for c in REFUSAL_CASES])
def test_neon_1_refusals(
    trial_env: dict[str, object],
    name: str,
    setup: RefusalSetup,
    expected_code: str,
) -> None:
    ws, lane, env = setup(trial_env)
    result = run_arm(ws, lane, environ=env)

    assert expected_code in result.refusals
    assert (result.returncode, result.reported_model, result.stream_path) == (None, None, None)
    assert not trial_env["record_path"].exists()


@pytest.mark.parametrize(
    ("reported", "expected_model"),
    [("gemini-4-neon", "gemini-4-neon"), (None, None)],
    ids=["substituted-model", "missing-init"],
)
def test_neon_1_substituted_model_refuses(
    trial_env: dict[str, object],
    reported: str | None,
    expected_model: str | None,
) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    client = _write_stand_in_client(
        trial_env["tmp_path"] / f"stand-in-{reported or 'no-init'}",
        trial_env["record_path"],
        reported_model=reported,
    )
    sub_ws = replace(ws, client=client)

    result = run_arm(sub_ws, _lane(), environ=trial_env["caller_env"])

    assert result.refusals == ("model-substituted",)
    assert result.returncode == 0
    assert result.reported_model == expected_model
    assert result.stream_path == sub_ws.evidence / "stream.jsonl"
    assert trial_env["record_path"].exists()


def test_neon_1_f1_refuses_writable_checkout_file_before_child_mutates(trial_env: dict[str, object]) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    client = _write_stand_in_client(
        trial_env["tmp_path"] / "stand-in-mutator",
        trial_env["record_path"],
        extra_code="Path('app.txt').write_text('changed by child', encoding='utf-8')\n",
    )
    (ws.checkout / "app.txt").chmod(0o644)

    result = run_arm(replace(ws, client=client), _lane(), environ=trial_env["caller_env"])

    assert "isolation-missing" in result.refusals
    assert (result.returncode, result.reported_model, result.stream_path) == (None, None, None)
    assert not trial_env["record_path"].exists()
    assert (ws.checkout / "app.txt").read_text(encoding="utf-8") == "seeded\n"


def test_neon_1_f1_allows_readonly_nested_checkout_tree(trial_env: dict[str, object]) -> None:
    def _create(checkout: Path) -> None:
        (checkout / "sub").mkdir()
        (checkout / "sub" / "nested.txt").write_text("nested\n", encoding="utf-8")

    ws = _add_committed_entry(trial_env, _create)
    result = run_arm(ws, _lane(), environ=trial_env["caller_env"])

    assert (result.refusals, result.returncode, result.reported_model) == ((), 0, NEON_LOW)


def test_neon_1_f2_refuses_symlinked_evidence_to_prod_state(trial_env: dict[str, object]) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    prod_dir = Path(trial_env["caller_env"]["ORCH_DB"]).parent
    prod_dir.mkdir(parents=True, exist_ok=True)
    ws.worker_root.mkdir(parents=True, exist_ok=True)
    ws.evidence.symlink_to(prod_dir, target_is_directory=True)

    result = run_arm(ws, _lane(), environ=trial_env["caller_env"])

    assert "isolation-missing" in result.refusals
    assert (result.returncode, result.reported_model, result.stream_path) == (None, None, None)
    assert not (prod_dir / "stream.jsonl").exists()
    assert not trial_env["record_path"].exists()


def test_neon_1_f2_allows_precreated_isolated_worker_dirs(trial_env: dict[str, object]) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    prod_dir = Path(trial_env["caller_env"]["ORCH_DB"]).parent
    prod_dir.mkdir(parents=True, exist_ok=True)
    ws.home.mkdir(parents=True, exist_ok=True)
    ws.evidence.mkdir(parents=True, exist_ok=True)

    result = run_arm(ws, _lane(), environ=trial_env["caller_env"])

    assert (result.refusals, result.returncode, result.reported_model) == ((), 0, NEON_LOW)
    assert result.stream_path == ws.evidence / "stream.jsonl"
    assert result.stream_path.is_file()
    assert not (prod_dir / "stream.jsonl").exists()


def test_neon_1_f3_refuses_relative_worker_and_checkout_roots(
    trial_env: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    monkeypatch.chdir(trial_env["tmp_path"])

    rel_worker_ws = replace(ws, worker_root=Path("worker"))
    worker_result = run_arm(rel_worker_ws, _lane(), environ=trial_env["caller_env"])
    assert "isolation-missing" in worker_result.refusals
    assert (worker_result.returncode, worker_result.reported_model, worker_result.stream_path) == (None, None, None)
    assert not (trial_env["tmp_path"] / "worker").exists()
    with pytest.raises(ValueError, match="worker_root"):
        build_invocation(rel_worker_ws, _lane())

    rel_checkout_ws = replace(ws, checkout=Path("checkout"))
    checkout_result = run_arm(rel_checkout_ws, _lane(), environ=trial_env["caller_env"])
    assert "isolation-missing" in checkout_result.refusals
    assert (checkout_result.returncode, checkout_result.reported_model, checkout_result.stream_path) == (None, None, None)
    with pytest.raises(ValueError, match="checkout"):
        build_invocation(rel_checkout_ws, _lane())

    assert not trial_env["record_path"].exists()


def test_neon_1_f3_absolute_worker_paths_remain_usable_across_cwd(
    trial_env: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    monkeypatch.chdir(trial_env["tmp_path"])

    result = run_arm(ws, _lane(), environ=trial_env["caller_env"])

    assert (result.refusals, result.returncode, result.reported_model) == ((), 0, NEON_LOW)
    record = json.loads(trial_env["record_path"].read_text(encoding="utf-8"))
    assert record["home_entries"] == []
    assert record["brief_exists"] is True
    assert record["evidence_exists"] is True


class FakeTransport:
    now = 100.0
    start_error: Exception | None = None
    wrong_nonce = False
    gone: bool | None | Exception = True
    poll_state: PollState = "running"

    def __init__(self) -> None:
        self.starts: list[str] = []
        self.terminated: list[WorkerHandle] = []
        self.confirmed: list[WorkerHandle] = []

    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle:
        assert invocation.stdin_path.read_text() == BLIND_BRIEF
        assert stream_path == Path(invocation.env["QA_EVIDENCE_DIR"]) / "stream.jsonl"
        self.starts.append(nonce)
        if self.start_error:
            raise self.start_error
        return WorkerHandle("foreign" if self.wrong_nonce else nonce, "worker-1")

    def poll(self, handle: WorkerHandle) -> PollResult:
        assert handle == WorkerHandle(self.starts[-1], "worker-1")
        return PollResult(
            self.poll_state, "foreign" if self.wrong_nonce else handle.nonce,
            0 if self.poll_state == "exited" else None,
        )

    def terminate(self, handle: WorkerHandle) -> None:
        self.terminated.append(handle)

    def confirm_gone(self, handle: WorkerHandle) -> bool | None:
        self.confirmed.append(handle)
        if isinstance(self.gone, Exception):
            raise self.gone
        return self.gone


@pytest.fixture
def trial_runner(trial_env):
    transport = FakeTransport()

    def create(**kwargs):
        return GeminiTrialRunner(
            trial_env["ws"], transport, trial_env["tmp_path"] / "attempts",
            clock=lambda: transport.now, timeout_seconds=10, environ=trial_env["caller_env"], **kwargs,
        )

    return create, transport, trial_env["ws"]


@pytest.mark.parametrize("outcome", ["completed", "ambiguous", "cancelled", "timeout"])
def test_neon_2_lifecycle(trial_runner, outcome):
    create, transport, ws = trial_runner
    runner = create()
    lane = _lane()
    assert runner.ping() == f"gemini-trial:{NEON_LOW}"
    assert "gemini-trial" not in registered()
    if outcome == "ambiguous":
        transport.start_error = OSError("lost launch response")
        with pytest.raises(RunnerOutage, match="attempt-uncertain"):
            runner.launch(lane)
        agent_id = create().attempt_id_for_lane(lane.lane_id)
        for call, arg in [(runner.status, agent_id), (runner.collect_result, agent_id), (create().launch, lane)]:
            with pytest.raises(RunnerOutage, match="attempt-uncertain"):
                call(arg)
    else:
        launched = runner.launch(lane)
        agent_id = launched.agent_id
        assert launched.adopted is False
        assert runner.describe(agent_id).version == NEON_LOW
        assert runner.status(agent_id) == "running"
        with pytest.raises(RunnerOutage, match="attempt-running"):
            runner.collect_result(agent_id)
    stream = ws.evidence / "stream.jsonl"
    if outcome == "completed":
        stream.write_text(json.dumps({"event": "init", "init": {"model": NEON_LOW}}))
        transport.poll_state = "exited"
        assert runner.status(agent_id) == "ended"
        result = create().collect_result(agent_id)
        assert (result.returncode, result.reported_model, result.torn_down) == (0, NEON_LOW, False)
        transport.now += 20
    if outcome == "timeout":
        transport.now += 10
        assert create().status(agent_id) == "ended"
        assert not ws.worker_root.exists()
    create().stop(agent_id)
    runner.stop(agent_id)
    assert runner.status(agent_id) == "ended"
    assert not ws.worker_root.exists()
    result = create().collect_result(agent_id)
    assert result.state == "torn-down" and result.torn_down
    assert (result.lane_id, result.agent_id, result.outcome) == (lane.lane_id, agent_id, outcome)
    assert (result.stream_path, result.refusals) == (stream, ())
    assert result.reported_model == (NEON_LOW if outcome == "completed" else None)
    assert transport.starts == [result.nonce]
    handle = WorkerHandle(result.nonce, None if outcome == "ambiguous" else "worker-1")
    assert transport.terminated == transport.confirmed == [handle]


def test_neon_2_replay_never_starts_twice(trial_runner):
    create, transport, ws = trial_runner
    runner = create()
    lane = replace(_lane(), lane_id="../../lane")
    launched = runner.launch(lane)
    for other in (runner, create()):
        adopted = other.launch(lane)
        assert adopted == launched and adopted.adopted is True
    runner.stop(launched.agent_id)
    adopted = create().launch(lane)
    assert adopted == launched and adopted.adopted is True
    assert not ws.worker_root.exists()
    assert len(transport.starts) == 1


def test_neon_2_interrupted_reservation(trial_runner, monkeypatch):
    create, transport, _ = trial_runner

    def interrupt(invocation, nonce, stream_path):
        with pytest.raises(RunnerOutage, match="attempt-busy"):
            create().launch(_lane())
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(transport, "start", interrupt)
        with pytest.raises(KeyboardInterrupt):
            create().launch(_lane())
    runner = create()
    with pytest.raises(RunnerOutage, match="attempt-uncertain"):
        runner.launch(_lane())
    assert not transport.starts
    agent_id = runner.attempt_id_for_lane(_lane().lane_id)
    runner.stop(agent_id)
    result = runner.collect_result(agent_id)
    assert transport.confirmed == [WorkerHandle(result.nonce)]
    assert result.outcome == "ambiguous"


def test_neon_2_identity_bound_status(trial_runner):
    create, transport, _ = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    for foreign in ("foreign", agent_id + "0", "gemini-trial-" + "0" * 24):
        for method in (runner.status, runner.stop, runner.collect_result, runner.describe):
            with pytest.raises(LaunchFailed, match="identity-mismatch"):
                method(foreign)
    transport.wrong_nonce = True
    transport.poll_state = "exited"
    with pytest.raises(LaunchFailed, match="identity-mismatch"):
        runner.status(agent_id)
    transport.wrong_nonce = False
    transport.poll_state = "unknown"
    with pytest.raises(RunnerOutage, match="status-unknown"):
        runner.status(agent_id)
    assert not transport.terminated
    runner.stop(agent_id)
    transport.wrong_nonce = True
    lane = replace(_lane(), lane_id="other")
    with pytest.raises(RunnerOutage, match="identity-mismatch"):
        runner.launch(lane)
    runner.stop(create().attempt_id_for_lane(lane.lane_id))
    assert transport.confirmed[-1] == WorkerHandle(transport.starts[-1])


@pytest.mark.parametrize("gone", [None, False, OSError("lost confirmation")])
def test_neon_2_unknown_shutdown_blocks_next_start(trial_runner, gone):
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    transport.gone = gone
    transport.now += 10
    with pytest.raises(RunnerOutage, match="shutdown-unknown"):
        runner.collect_result(agent_id)
    with pytest.raises(RunnerOutage, match="shutdown-unknown"):
        create().stop(agent_id)
    assert ws.worker_root.exists()
    lane = replace(_lane(), lane_id="other")
    for other in (runner, create()):
        for method in (other.status, other.collect_result):
            with pytest.raises(RunnerOutage, match="shutdown-unknown"):
                method(agent_id)
        with pytest.raises(RunnerOutage, match="shutdown-unknown-blocks-start"):
            other.launch(lane)
        with pytest.raises(RunnerOutage, match="shutdown-unknown-blocks-start"):
            other.ping()
    assert len(transport.starts) == 1
    transport.gone = True
    create().stop(agent_id)
    assert not ws.worker_root.exists()
    assert runner.collect_result(agent_id).outcome == "timeout"
    runner.launch(lane)
    assert len(transport.starts) == 2


@pytest.mark.parametrize("state,model", [("running", "other"), ("exited", "other"), ("exited", None)])
def test_neon_2_refuses_substitution(trial_runner, state, model):
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    if model:
        (ws.evidence / "stream.jsonl").write_text(json.dumps({"event": "init", "init": {"model": model}}))
    transport.poll_state = state
    result = runner.collect_result(agent_id)
    assert result.refusals == ("model-substituted",)
    assert result.torn_down == (state == "running")
    runner.stop(agent_id)
    assert create().collect_result(agent_id).refusals == result.refusals


def test_neon_2_refuses_unsafe_launch(trial_runner, trial_env):
    create, transport, ws = trial_runner
    with pytest.raises(LaunchFailed, match="live-not-authorized"):
        create(live=True).launch(_lane())
    with pytest.raises(LaunchFailed, match="invalid-lane-id"):
        create().launch(replace(_lane(), lane_id=" "))
    with pytest.raises(LaunchFailed, match="unsupported-model"):
        create().launch(_lane("other"))
    for path in (trial_env["dev_home"], Path(trial_env["caller_env"]["ORCH_DB"]).parent, ws.worker_root):
        with pytest.raises((ValueError, LaunchFailed)):
            GeminiTrialRunner(ws, transport, path, environ=trial_env["caller_env"]).launch(_lane())
    assert not transport.starts


@pytest.mark.parametrize("damage", ["schema", "nonce", "symlink"])
def test_neon_2_corrupt_record_blocks_start(trial_runner, tmp_path, damage):
    create, transport, _ = trial_runner
    create().launch(_lane())
    (record,) = (tmp_path / "attempts").glob("*.json")
    if damage == "symlink":
        record.symlink_to(record.rename(tmp_path / "moved"))
    elif damage == "nonce":
        record.write_text(json.dumps({**json.loads(record.read_text()), "nonce": "foreign"}))
    else:
        record.write_text("{}")
    with pytest.raises(RunnerOutage, match="attempt-record-corrupt"):
        create().launch(replace(_lane(), lane_id="other"))
    assert len(transport.starts) == 1


def test_neon_2_never_removes_replaced_workspace(trial_runner, tmp_path):
    create, _, ws = trial_runner
    agent_id = create().launch(_lane()).agent_id
    ws.worker_root.rename(tmp_path / "original")
    ws.worker_root.mkdir()
    with pytest.raises(RunnerOutage, match="isolation-missing"):
        create().stop(agent_id)
    assert ws.worker_root.exists()


def _stop_and_relaunch(create, agent_id, ws):
    runner = create()
    runner.stop(agent_id)
    create().stop(agent_id)
    assert not ws.worker_root.exists()
    result = runner.collect_result(agent_id)
    assert result.torn_down
    assert runner.ping() == f"gemini-trial:{NEON_LOW}"
    assert not runner.launch(replace(_lane(), lane_id="other")).adopted
    return result


@pytest.mark.parametrize("location", ["home", "evidence"])
def test_neon_2_stop_removes_readonly_cache(trial_runner, location):
    create, _, ws = trial_runner
    agent_id = create().launch(_lane()).agent_id
    cache = ws.worker_root / location / "go/pkg/mod/cache"
    cache.mkdir(parents=True)
    archive = cache / "mod.zip"
    archive.write_bytes(b"module")
    archive.chmod(0o444)
    (cache / "outside").symlink_to(ws.checkout)
    cache.chmod(0o555)
    cache.parent.chmod(0o555)

    assert _stop_and_relaunch(create, agent_id, ws).outcome == "cancelled"
    assert not ws.checkout.stat().st_mode & 0o222


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo", "evidence-symlink", "evidence-loop"])
def test_neon_2_stop_skips_unsafe_stream(trial_runner, tmp_path, kind):
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    transport.poll_state = "exited"
    assert runner.status(agent_id) == "ended"
    stream = ws.evidence / "stream.jsonl"
    outside = tmp_path / "stream.jsonl"
    outside.write_text(json.dumps({"event": "init", "init": {"model": NEON_LOW}}))
    if kind == "symlink":
        stream.write_text(outside.read_text())
        assert runner.collect_result(agent_id).reported_model == NEON_LOW
        stream.unlink()
        stream.symlink_to(outside)
    elif kind == "directory":
        stream.mkdir()
    elif kind == "fifo":
        os.mkfifo(stream)
    else:
        ws.evidence.rmdir()
        ws.evidence.symlink_to(tmp_path if kind == "evidence-symlink" else ws.evidence)

    result = _stop_and_relaunch(create, agent_id, ws)
    assert outside.is_file()
    assert result.outcome == "completed"
    assert result.reported_model is None
    assert result.refusals == ("model-substituted",)


def _stop_proof(invocation: Invocation, **changes: object) -> dict[str, object]:
    return {
        "check": "gemini-stop", "schema_version": stop_check.SCHEMA_VERSION, "status": "ready", "reason": None,
        "cases": dict.fromkeys(stop_check.CASES, "pass"), "descendants": dict.fromkeys(stop_check.CASES, "none"),
        "profile": stop_profile(invocation), "runtime": stop_runtime(), "isolation": dict(stop_check.ISOLATION),
        "unobservable": list(stop_check.UNOBSERVABLE), **changes,
    }


@pytest.mark.parametrize(("change", "code"), [
    (lambda inv, other: None, "teardown-proof-missing"),
    (lambda inv, other: ["gemini-stop"], "teardown-proof-missing"),
    (lambda inv, other: _stop_proof(inv, check="other"), "teardown-proof-missing"),
    (lambda inv, other: _stop_proof(inv, schema_version=1), "teardown-proof-stale"),
    (lambda inv, other: _stop_proof(inv, runtime={**stop_runtime(), "digest": "sha256:0"}), "teardown-proof-stale"),
    (lambda inv, other: _stop_proof(inv, status="refused"), "teardown-proof-refused"),
    (lambda inv, other: _stop_proof(inv, reason="shutdown-unknown"), "teardown-proof-refused"),
    (lambda inv, other: _stop_proof(
        inv, cases={**dict.fromkeys(stop_check.CASES, "pass"), "replay": "shutdown-unknown"}), "teardown-proof-refused"),
    (lambda inv, other: _stop_proof(inv, isolation={**stop_check.ISOLATION, "network": "unproven"}),
     "teardown-proof-refused"),
    (lambda inv, other: _stop_proof(inv, profile=stop_profile(other)), "teardown-proof-mismatch"),
    (lambda inv, other: _stop_proof(inv), None),
])
def test_teardown_refusal_codes(trial_runner, change, code):
    create, _, ws = trial_runner
    invocation = create().invocation(_lane())
    other = build_invocation(replace(ws, origin=None), _lane())
    assert teardown_refusal(change(invocation, other), invocation) == code
    assert teardown_refusal(change(other, invocation), other) == code


def test_stop_proof_digests_match_the_stop_check(trial_runner, tmp_path):
    create, _, ws = trial_runner
    runner = create()
    invocation = runner.invocation(_lane())
    assert invocation == build_invocation(ws, _lane())
    assert not ws.worker_root.exists()
    assert not any((tmp_path / "attempts").iterdir())
    for inv in (invocation, build_invocation(replace(ws, origin=None), _lane())):
        assert stop_profile(inv) == stop_check._profile(inv)
    assert stop_profile(invocation) != stop_profile(build_invocation(replace(ws, origin=None), _lane()))
    assert stop_runtime() == stop_check._runtime()
    assert [stop_profile(inv)["digest"] for inv in (invocation, build_invocation(replace(ws, origin=None), _lane()))] == [
        "sha256:e48742e5219e97cd4a00c84cda7f65677341849097df982a356a2351e879fc35",
        "sha256:84782365d559879d9eefecceb05d085582a3de7f8b275698ebdf662fdc2e0b74",
    ]
    assert (
        gemini_trial._STOP_SCHEMA, gemini_trial._STOP_CASES, gemini_trial._STOP_ISOLATION,
        gemini_trial._STOP_UNOBSERVABLE,
    ) == (stop_check.SCHEMA_VERSION, stop_check.CASES, stop_check.ISOLATION, stop_check.UNOBSERVABLE)
    with pytest.raises(ValueError, match="unsupported model"):
        runner.invocation(_lane(model="other"))


def _qa_config() -> QaConfig:
    return QaConfig(
        runners=(QaRunner("local-docker", "qa-local"),),
        lane=QaLane(boot="make boot", base_url="http://127.0.0.1:3000", doctor=("curl -sf /healthz",)),
        profile="full-stack",
        fixtures_load="make seed",
    )


def _recorded_stream(*events: dict[str, object]) -> bytes:
    return ("\n".join(json.dumps(event) for event in events) + "\n").encode("utf-8")


def _recorded_observations() -> bytes:
    records: list[dict[str, object]] = [
        {"kind": "probe", "capability": capability, "ok": True, "detail": "ok"}
        for capability in (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS)
    ]
    records.append(
        {
            "kind": "browser",
            "action": "navigate",
            "expected": [{"kind": "navigation", "method": "GET", "status": 200}],
            "observed": [{"kind": "navigation", "method": "GET", "resource_type": "document", "status": 200, "at_ms": 12}],
            "instrumentation": {
                "response": caps.MEASURED,
                "requestfailed": caps.MEASURED,
                "console": caps.MEASURED,
                "weberror": caps.MEASURED,
            },
            "truncated": False,
            "duration_ms": 25,
            "viewport": {"width": 1280, "height": 720},
        }
    )
    records.append({"kind": "done"})
    return ("\n".join(json.dumps(record) for record in records) + "\n").encode("utf-8")


def _launch_and_record(
    trial_runner,
    *,
    include_observations: bool = True,
    stream_events: tuple[dict[str, object], ...] = (
        {"event": "init", "init": {"model": NEON_LOW}},
        {"event": "result", "result": {"status": "SUCCESS"}},
    ),
):
    create, transport, ws = trial_runner
    runner = create()
    lane = _lane()
    agent_id = runner.launch(lane).agent_id
    stream_bytes = _recorded_stream(*stream_events)
    (ws.evidence / "stream.jsonl").write_bytes(stream_bytes)
    obs_bytes = _recorded_observations() if include_observations else None
    if obs_bytes is not None:
        (ws.evidence / "observations.jsonl").write_bytes(obs_bytes)
    transport.poll_state = "exited"
    assert runner.status(agent_id) == "ended"
    return create, runner, transport, ws, agent_id, stream_bytes, obs_bytes


def test_neon_3_collect_outcome_from_recorded_worker(trial_runner, tmp_path: Path) -> None:
    create, runner, transport, ws, agent_id, stream_bytes, obs_bytes = _launch_and_record(trial_runner)
    assert obs_bytes is not None
    out_dir = tmp_path / "collected"

    outcome = runner.collect(agent_id, qa=_qa_config(), run_id="run-neon-3", lane_no=1, out_dir=out_dir)

    assert isinstance(outcome, ArmOutcome)
    assert outcome.provider == "gemini-trial"
    assert (outcome.agent_id, outcome.lane_id, outcome.run_id) == (agent_id, _lane().lane_id, "run-neon-3")
    assert outcome.nonce == transport.starts[-1]
    assert outcome.origin == "rehearsal"
    assert outcome.result_status == "SUCCESS"
    assert outcome.attempt.outcome == "completed"
    assert outcome.attempt.returncode == 0
    assert outcome.attempt.reported_model == NEON_LOW
    assert outcome.attempt.refusals == ()
    assert outcome.attempt.state == "torn-down" and outcome.attempt.torn_down is True

    assert outcome.observations.complete is True
    assert all(cap.status == caps.MEASURED for cap in outcome.observations.capabilities)
    assert len(outcome.observations.browser) == 1
    assert outcome.env_manifest["origin"] == "rehearsal"
    assert outcome.env_manifest["complete"] is True
    assert outcome.env_manifest["parity"] is True

    assert outcome.evidence_dir == out_dir
    assert outcome.result_path == out_dir / qa_storage.RESULT_NAME
    assert outcome.bundle_path == out_dir / qa_storage.BUNDLE_NAME
    result_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert result_doc["run_id"] == "run-neon-3"
    assert result_doc["lane"] == 1
    assert result_doc["commit"] == ws.revision
    assert result_doc["nonce"] == outcome.nonce
    assert result_doc["provider"] == "gemini-trial"
    assert result_doc["origin"] == "rehearsal"
    assert result_doc["artifacts"] == [
        {
            "path": "observations.jsonl",
            "sha256": hashlib.sha256(obs_bytes).hexdigest(),
            "size": len(obs_bytes),
        },
        {
            "path": "stream.jsonl",
            "sha256": hashlib.sha256(stream_bytes).hexdigest(),
            "size": len(stream_bytes),
        },
    ]
    manifest_doc = json.loads((out_dir / qa_evidence.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest_doc["run_id"] == "run-neon-3"
    assert manifest_doc["commit"] == ws.revision
    assert manifest_doc["files"] == result_doc["artifacts"]
    with tarfile.open(outcome.bundle_path, "r:gz") as tar:
        assert sorted(tar.getnames()) == ["observations.jsonl", "stream.jsonl"]

    assert not ws.worker_root.exists()
    assert create().collect_result(agent_id).state == "torn-down"

    with pytest.raises(LaunchFailed, match="evidence-root-reused"):
        runner.collect(agent_id, qa=_qa_config(), run_id="run-neon-3", lane_no=1, out_dir=out_dir)

    second_out = tmp_path / "collected-after-teardown"
    after_teardown = runner.collect(agent_id, qa=_qa_config(), run_id="run-neon-3", lane_no=1, out_dir=second_out)
    assert after_teardown.observations.complete is False
    assert after_teardown.result_status is None
    assert json.loads(after_teardown.result_path.read_text(encoding="utf-8"))["artifacts"] == []


def test_neon_3_collect_missing_observations_and_unsafe_out_dir(trial_runner, tmp_path: Path) -> None:
    _, runner, _, ws, agent_id, _, _ = _launch_and_record(trial_runner, include_observations=False)

    with pytest.raises(LaunchFailed, match="isolation-missing"):
        runner.collect(agent_id, qa=_qa_config(), run_id="run-missing-obs", lane_no=1, out_dir=ws.worker_root / "out")
    assert ws.worker_root.exists()

    out_dir = tmp_path / "collected-no-obs"
    outcome = runner.collect(agent_id, qa=_qa_config(), run_id="run-missing-obs", lane_no=1, out_dir=out_dir)
    assert outcome.observations.complete is False
    assert outcome.env_manifest["complete"] is False
    assert not ws.worker_root.exists()


@pytest.mark.parametrize("bad_entry", ["symlink", "reserved"])
def test_neon_3_collect_refuses_unsafe_evidence_entries(trial_runner, tmp_path: Path, bad_entry: str) -> None:
    _, runner, _, ws, agent_id, _, _ = _launch_and_record(trial_runner)
    if bad_entry == "symlink":
        secret = tmp_path / "outside-secret.txt"
        secret.write_text("secret\n", encoding="utf-8")
        (ws.evidence / "leak.txt").symlink_to(secret)
    else:
        (ws.evidence / qa_storage.RESULT_NAME).write_text("{}", encoding="utf-8")

    out_dir = tmp_path / f"out-{bad_entry}"
    with pytest.raises(RunnerOutage, match="isolation-missing"):
        runner.collect(agent_id, qa=_qa_config(), run_id="run-unsafe", lane_no=1, out_dir=out_dir)
    assert not out_dir.exists()


def test_neon_3_synthetic_evidence_cannot_qualify_live(trial_runner, tmp_path: Path) -> None:
    create, runner, _, _, agent_id, _, _ = _launch_and_record(trial_runner)
    outcome = runner.collect(agent_id, qa=_qa_config(), run_id="run-rehearsal", lane_no=1, out_dir=tmp_path / "out")

    refusals = qa_trial_readiness._check_origin(outcome, "gemini-trial", "live")
    pairs = {(refusal.code, refusal.field) for refusal in refusals}
    assert ("simulated_or_unknown_receipt", "origin") in pairs
    assert ("simulated_or_unknown_receipt", "env_manifest.origin") in pairs

    with pytest.raises(LaunchFailed, match="live-not-authorized"):
        create(live=True).launch(replace(_lane(), lane_id="qa-live-check"))


@pytest.mark.parametrize("case", ["answer-key-copy", "peer-inside-worker", "outside-ancestor"])
def test_neon_3_answer_key_or_peer_inside_worker_refuses(trial_env: dict[str, object], case: str) -> None:
    tmp_path: Path = trial_env["tmp_path"]
    ws: TrialWorkspace = trial_env["ws"]
    caller_env: dict[str, str] = trial_env["caller_env"]
    record_path: Path = trial_env["record_path"]

    answer_key = tmp_path / "answer-key.json"
    answer_key.write_text('{"answer": "redacted-defect-id"}\n', encoding="utf-8")

    if case == "answer-key-copy":
        ws.evidence.mkdir(parents=True, exist_ok=True)
        (ws.evidence / "copied-key.json").write_bytes(answer_key.read_bytes())
        bad_ws = replace(ws, outside=(answer_key,))
    elif case == "peer-inside-worker":
        peer_dir = ws.worker_root / "peer-evidence"
        peer_dir.mkdir(parents=True, exist_ok=True)
        (peer_dir / "result.json").write_text('{"peer": true}\n', encoding="utf-8")
        bad_ws = replace(ws, outside=(peer_dir,))
    else:
        bad_ws = replace(ws, outside=(ws.worker_root.parent,))

    transport = FakeTransport()
    runner = GeminiTrialRunner(
        bad_ws,
        transport,
        tmp_path / f"attempts-{case}",
        clock=lambda: transport.now,
        timeout_seconds=10,
        environ=caller_env,
    )
    with pytest.raises(LaunchFailed, match="blinding-violation"):
        runner.launch(_lane())
    assert transport.starts == []

    arm_run = run_arm(bad_ws, _lane(), environ=caller_env)
    assert "blinding-violation" in arm_run.refusals
    assert (arm_run.returncode, arm_run.reported_model, arm_run.stream_path) == (None, None, None)
    assert not record_path.exists()


def test_neon_3_answer_key_outside_worker_allows_launch(trial_env: dict[str, object]) -> None:
    tmp_path: Path = trial_env["tmp_path"]
    ws: TrialWorkspace = trial_env["ws"]
    caller_env: dict[str, str] = trial_env["caller_env"]

    answer_key = tmp_path / "answer-key.json"
    answer_key.write_text('{"answer": "redacted-defect-id"}\n', encoding="utf-8")
    clean_ws = replace(ws, outside=(answer_key,))

    transport = FakeTransport()
    runner = GeminiTrialRunner(
        clean_ws,
        transport,
        tmp_path / "attempts-control",
        clock=lambda: transport.now,
        timeout_seconds=10,
        environ=caller_env,
    )
    launched = runner.launch(_lane())
    assert launched.adopted is False
    assert len(transport.starts) == 1


class _RecordingTransport(FakeTransport):
    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle:
        self.starts.append(nonce)
        return WorkerHandle(nonce, "worker-1")


@pytest.mark.parametrize("launch_path", ["run-arm", "runner-launch"])
@pytest.mark.parametrize(
    "case",
    [
        "brief-contains-key",
        "brief-embeds-key-text",
        "brief-embeds-key-via-trial-formatter",
        "brief-merges-pretty-key-via-trial-formatter",
        "brief-merges-short-json-answer",
        "brief-embeds-short-plain-answer",
        "brief-merges-short-int-answer",
        "reset-copies-peer",
        "reset-embeds-peer",
        "reset-embeds-short-peer-answer",
    ],
)
def test_neon_3_f1_refuses_prepared_root_blinding_leaks(
    trial_env: dict[str, object],
    case: str,
    launch_path: str,
) -> None:
    tmp_path: Path = trial_env["tmp_path"]
    ws: TrialWorkspace = trial_env["ws"]
    caller_env: dict[str, str] = trial_env["caller_env"]
    record_path: Path = trial_env["record_path"]

    worker_root = tmp_path / f"worker-{launch_path}-{case}"
    manifest = qa_provider_trial.build_manifest()
    if case in ("reset-copies-peer", "reset-embeds-peer", "reset-embeds-short-peer-answer"):
        peer_dir = tmp_path / "peer-evidence"
        peer_dir.mkdir()
        peer_report = peer_dir / "report.json"
        if case == "reset-embeds-short-peer-answer":
            peer_report.write_text(json.dumps(manifest.cases[1].expected_result), encoding="utf-8")
        else:
            peer_report.write_text('{"peer": "verdict"}\n', encoding="utf-8")
        orig_reset = ws.reset_fixture

        def _leaky_reset() -> None:
            orig_reset()
            (worker_root / "evidence").mkdir(parents=True, exist_ok=True)
            if case == "reset-copies-peer":
                payload = peer_report.read_bytes()
            elif case == "reset-embeds-peer":
                payload = b"Peer summary: " + peer_report.read_bytes()
            else:
                payload = json.dumps({"verdict": json.loads(peer_report.read_text(encoding="utf-8"))}).encode("utf-8")
            (worker_root / "evidence" / "copy").write_bytes(payload)

        bad_ws = replace(ws, worker_root=worker_root, outside=(peer_dir,), reset_fixture=_leaky_reset)
        lane = _lane()
    else:
        key = tmp_path / "answer-key.json"
        if case == "brief-merges-pretty-key-via-trial-formatter":
            key.write_text(
                '{\n  "expected_result": "fail",\n  "expected_cause": "ticket 4 title mismatch"\n}\n',
                encoding="utf-8",
            )
        elif case == "brief-merges-short-json-answer":
            key.write_text(json.dumps(manifest.cases[1].expected_result), encoding="utf-8")
        elif case == "brief-embeds-short-plain-answer":
            key.write_text(f"{manifest.cases[1].expected_result}\n", encoding="utf-8")
        elif case == "brief-merges-short-int-answer":
            key.write_text(json.dumps(manifest.cases[2].doctor_status), encoding="utf-8")
        else:
            key.write_text(
                '{"expected_cause":"ticket 4 title mismatch","expected_result":"fail"}',
                encoding="utf-8",
            )
        bad_ws = replace(ws, worker_root=worker_root, outside=(key,))
        if case == "brief-contains-key":
            brief = key.read_text(encoding="utf-8")
        elif case in ("brief-embeds-key-text", "brief-embeds-short-plain-answer"):
            brief = "Assignment: " + key.read_text(encoding="utf-8")
        else:
            probe_job = ProbeJob(lane=_lane().lane_id, run_id="run-1", runner="local-docker", probes=())
            key_doc = json.loads(key.read_text(encoding="utf-8"))
            if case == "brief-embeds-key-via-trial-formatter":
                payload = key_doc
            elif case == "brief-merges-short-json-answer":
                payload = {**manifest.blinded_case_payload(), "expected_result": key_doc}
            elif case == "brief-merges-short-int-answer":
                payload = {**manifest.blinded_case_payload(), "doctor_status": key_doc}
            else:
                payload = {**manifest.blinded_case_payload(), **key_doc}
            brief = qa_provider_trial._blinded_brief("gemini-trial", probe_job, payload)
        lane = replace(_lane(), brief=brief)

    if launch_path == "run-arm":
        arm_run = run_arm(bad_ws, lane, environ=caller_env)
        assert "blinding-violation" in arm_run.refusals
        assert (arm_run.returncode, arm_run.reported_model, arm_run.stream_path) == (None, None, None)
        assert not record_path.exists()
        return

    transport = _RecordingTransport()
    runner = GeminiTrialRunner(
        bad_ws,
        transport,
        tmp_path / f"attempts-f1-{case}",
        clock=lambda: transport.now,
        timeout_seconds=10,
        environ=caller_env,
    )
    with pytest.raises(LaunchFailed, match="blinding-violation"):
        runner.launch(lane)
    assert transport.starts == []
    assert runner.attempt_id_for_lane(lane.lane_id) is None


@pytest.mark.parametrize("brief_kind", ["plain", "trial-formatter"])
def test_neon_3_f1_blind_brief_and_clean_reset_still_succeeds(
    trial_env: dict[str, object],
    brief_kind: str,
) -> None:
    tmp_path: Path = trial_env["tmp_path"]
    ws: TrialWorkspace = trial_env["ws"]
    caller_env: dict[str, str] = trial_env["caller_env"]

    manifest = qa_provider_trial.build_manifest()
    key = tmp_path / "answer-key.json"
    key.write_text('{"expected_cause":"ticket 4 title mismatch","expected_result":"fail"}', encoding="utf-8")
    short_keys = tmp_path / "short-keys"
    short_keys.mkdir()
    (short_keys / "case01-result.json").write_text(json.dumps(manifest.cases[0].expected_result), encoding="utf-8")
    (short_keys / "case01-kind.json").write_text(json.dumps(manifest.cases[0].kind), encoding="utf-8")
    (short_keys / "case02-id.json").write_text(json.dumps(manifest.cases[1].case_id), encoding="utf-8")
    (short_keys / "case02-result.json").write_text(json.dumps(manifest.cases[1].expected_result), encoding="utf-8")
    (short_keys / "case03-status.json").write_text(json.dumps(manifest.cases[2].doctor_status), encoding="utf-8")
    (short_keys / "case03-result.json").write_text(json.dumps(manifest.cases[2].expected_result), encoding="utf-8")
    peer_dir = tmp_path / "peer-evidence"
    peer_dir.mkdir()
    (peer_dir / "report.json").write_text('{"peer": "verdict"}\n', encoding="utf-8")
    (peer_dir / "empty.json").write_text("{}\n", encoding="utf-8")

    if brief_kind == "plain":
        lane = _lane()
    else:
        probe_job = ProbeJob(lane=_lane().lane_id, run_id="run-1", runner="local-docker", probes=())
        blind_brief = qa_provider_trial._blinded_brief(
            "gemini-trial",
            probe_job,
            manifest.blinded_case_payload(),
        )
        lane = replace(_lane(), brief=blind_brief)

    outside = (key, short_keys, peer_dir)
    arm_ws = replace(ws, worker_root=tmp_path / f"worker-arm-{brief_kind}", outside=outside)
    arm_run = run_arm(arm_ws, lane, environ=caller_env)
    assert (arm_run.refusals, arm_run.returncode, arm_run.reported_model) == ((), 0, NEON_LOW)

    launch_ws = replace(ws, worker_root=tmp_path / f"worker-launch-{brief_kind}", outside=outside)
    transport = _RecordingTransport()
    runner = GeminiTrialRunner(
        launch_ws,
        transport,
        tmp_path / f"attempts-control-{brief_kind}",
        clock=lambda: transport.now,
        timeout_seconds=10,
        environ=caller_env,
    )
    launched = runner.launch(lane)
    assert launched.adopted is False
    assert len(transport.starts) == 1


def test_neon_3_f2_collect_preserves_evidence_on_timeout(trial_runner, tmp_path: Path) -> None:
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    stream_bytes = _recorded_stream(
        {"event": "init", "init": {"model": NEON_LOW}},
        {"event": "result", "result": {"status": "SUCCESS"}},
    )
    obs_bytes = _recorded_observations()
    (ws.evidence / "stream.jsonl").write_bytes(stream_bytes)
    (ws.evidence / "observations.jsonl").write_bytes(obs_bytes)
    transport.poll_state = "exited"
    transport.now += 11

    out_dir = tmp_path / "collected-timeout"
    outcome = runner.collect(agent_id, qa=_qa_config(), run_id="run-timeout", lane_no=1, out_dir=out_dir)

    assert outcome.attempt.outcome == "timeout"
    assert outcome.attempt.returncode is None
    assert outcome.attempt.reported_model == NEON_LOW
    assert outcome.attempt.refusals == ()
    assert outcome.attempt.state == "torn-down" and outcome.attempt.torn_down is True
    assert outcome.result_status == "SUCCESS"
    assert outcome.observations.complete is True
    assert outcome.env_manifest["complete"] is True
    result_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert result_doc["outcome"] == "timeout"
    assert result_doc["artifacts"] == [
        {
            "path": "observations.jsonl",
            "sha256": hashlib.sha256(obs_bytes).hexdigest(),
            "size": len(obs_bytes),
        },
        {
            "path": "stream.jsonl",
            "sha256": hashlib.sha256(stream_bytes).hexdigest(),
            "size": len(stream_bytes),
        },
    ]
    with tarfile.open(outcome.bundle_path, "r:gz") as tar:
        assert sorted(tar.getnames()) == ["observations.jsonl", "stream.jsonl"]
    assert not ws.worker_root.exists()
    handle = WorkerHandle(outcome.nonce, "worker-1")
    assert transport.terminated == transport.confirmed == [handle]


def test_neon_3_f2_collect_preserves_evidence_on_running_model_substitution(trial_runner, tmp_path: Path) -> None:
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    stream_bytes = _recorded_stream(
        {"event": "init", "init": {"model": "other"}},
        {"event": "result", "result": {"status": "SUCCESS"}},
    )
    obs_bytes = _recorded_observations()
    (ws.evidence / "stream.jsonl").write_bytes(stream_bytes)
    (ws.evidence / "observations.jsonl").write_bytes(obs_bytes)
    transport.poll_state = "running"

    out_dir = tmp_path / "collected-sub"
    outcome = runner.collect(agent_id, qa=_qa_config(), run_id="run-sub", lane_no=1, out_dir=out_dir)

    assert outcome.attempt.outcome == "cancelled"
    assert outcome.attempt.reported_model == "other"
    assert outcome.attempt.refusals == ("model-substituted",)
    assert outcome.attempt.state == "torn-down" and outcome.attempt.torn_down is True
    assert outcome.result_status == "SUCCESS"
    assert outcome.observations.complete is True
    result_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert [a["path"] for a in result_doc["artifacts"]] == ["observations.jsonl", "stream.jsonl"]
    assert not ws.worker_root.exists()
    handle = WorkerHandle(outcome.nonce, "worker-1")
    assert transport.terminated == transport.confirmed == [handle]


def test_neon_3_f2_collect_timeout_still_enforces_confirmed_shutdown(trial_runner, tmp_path: Path) -> None:
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    (ws.evidence / "stream.jsonl").write_bytes(
        _recorded_stream(
            {"event": "init", "init": {"model": NEON_LOW}},
            {"event": "result", "result": {"status": "SUCCESS"}},
        )
    )
    (ws.evidence / "observations.jsonl").write_bytes(_recorded_observations())
    transport.poll_state = "exited"
    transport.gone = False
    transport.now += 11

    out_dir = tmp_path / "collected-unconfirmed"
    with pytest.raises(RunnerOutage, match="shutdown-unknown"):
        runner.collect(agent_id, qa=_qa_config(), run_id="run-unconfirmed", lane_no=1, out_dir=out_dir)
    assert not out_dir.exists()
    assert ws.worker_root.exists()
    with pytest.raises(RunnerOutage, match="shutdown-unknown-blocks-start"):
        runner.launch(replace(_lane(), lane_id="other"))


def test_neon_3_f2_collect_timeout_with_unsafe_evidence_still_finishes_teardown(trial_runner, tmp_path: Path) -> None:
    create, transport, ws = trial_runner
    runner = create()
    agent_id = runner.launch(_lane()).agent_id
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("secret\n", encoding="utf-8")
    (ws.evidence / "leak.txt").symlink_to(secret)
    transport.now += 11

    out_dir = tmp_path / "collected-timeout-unsafe"
    with pytest.raises(RunnerOutage, match="isolation-missing"):
        runner.collect(agent_id, qa=_qa_config(), run_id="run-timeout-unsafe", lane_no=1, out_dir=out_dir)
    assert not out_dir.exists()
    assert not ws.worker_root.exists()
    assert secret.is_file()
    assert runner.collect_result(agent_id).state == "torn-down"
    assert runner.ping() == f"gemini-trial:{NEON_LOW}"


@pytest.fixture
def process_runner(trial_env):
    transports: list[LocalProcessTransport] = []

    def create(transport: LocalProcessTransport | None = None) -> tuple[GeminiTrialRunner, LocalProcessTransport]:
        transport = transport or LocalProcessTransport()
        transports.append(transport)
        runner = GeminiTrialRunner(
            trial_env["ws"], transport, trial_env["tmp_path"] / "attempts",
            clock=time.monotonic, timeout_seconds=60, environ=trial_env["caller_env"],
        )
        return runner, transport

    try:
        yield create, trial_env
    finally:
        for transport in transports:
            for _, proc in transport._procs.values():
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def _wait_for(predicate: Callable[[], bool], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _sleeping_client(trial_env: dict[str, object], pids: Path, launches: Path) -> None:
    _write_stand_in_client(
        trial_env["ws"].client,
        trial_env["record_path"],
        extra_code=(
            "import subprocess, time\n"
            f"with open({str(launches)!r}, 'a') as f: f.write('x')\n"
            "child = subprocess.Popen(['/bin/sleep', '60'])\n"
            f"Path({str(pids)!r} + '.tmp').write_text(f'{{os.getpid()}} {{child.pid}}')\n"
            f"os.replace({str(pids)!r} + '.tmp', {str(pids)!r})\n"
            "time.sleep(60)\n"
        ),
    )


def test_neon_3_local_process_transport_lifecycle(process_runner) -> None:
    create, trial_env = process_runner
    ws: TrialWorkspace = trial_env["ws"]
    obs = _recorded_observations()
    _write_stand_in_client(
        ws.client,
        trial_env["record_path"],
        extra_code=(
            "record['session_leader'] = os.getsid(0) == os.getpid()\n"
            f"(Path(os.environ['QA_EVIDENCE_DIR']) / 'observations.jsonl').write_bytes({obs!r})\n"
        ),
    )
    runner, _ = create()
    launched = runner.launch(_lane())
    assert launched.adopted is False
    _wait_for(lambda: runner.status(launched.agent_id) == "ended")

    outcome = runner.collect(
        launched.agent_id, qa=_qa_config(), run_id="run-neon-3", lane_no=1, out_dir=trial_env["tmp_path"] / "out",
    )

    record = json.loads(trial_env["record_path"].read_text(encoding="utf-8"))
    assert tuple(record["argv"]) == build_invocation(ws, _lane()).argv
    assert Path(record["cwd"]).resolve() == ws.checkout.resolve()
    assert record["stdin"] == BLIND_BRIEF
    assert record["session_leader"] is True
    assert record["env"]["QA_ORIGIN"] == ws.origin
    assert all(ws.origin not in arg for arg in record["argv"]) and ws.origin not in record["stdin"]

    result_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert outcome.nonce == launched.agent_id.removeprefix("gemini-trial-") == result_doc["nonce"]
    assert (outcome.attempt.outcome, outcome.attempt.returncode) == ("completed", 0)
    assert outcome.attempt.reported_model == NEON_LOW
    assert outcome.result_status == "SUCCESS"
    assert outcome.observations.complete is True
    assert outcome.attempt.state == "torn-down" and outcome.attempt.torn_down is True
    assert not ws.worker_root.exists()


def test_neon_3_local_process_stop_kills_group(process_runner) -> None:
    create, trial_env = process_runner
    pids = trial_env["tmp_path"] / "pids"
    _sleeping_client(trial_env, pids, trial_env["tmp_path"] / "launches")
    runner, _ = create()
    agent_id = runner.launch(_lane()).agent_id
    _wait_for(pids.exists)
    leader, grandchild = map(int, pids.read_text().split())
    assert runner.status(agent_id) == "running"

    runner.stop(agent_id)

    assert not _group_alive(leader)
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild, 0)
    result = runner.collect_result(agent_id)
    assert (result.state, result.outcome) == ("torn-down", "cancelled")
    assert runner.ping() == f"gemini-trial:{NEON_LOW}"


def test_neon_3_local_process_replay_reports_unknown(process_runner) -> None:
    create, trial_env = process_runner
    pids = trial_env["tmp_path"] / "pids"
    launches = trial_env["tmp_path"] / "launches"
    _sleeping_client(trial_env, pids, launches)
    runner_a, _ = create()
    launched = runner_a.launch(_lane())
    _wait_for(pids.exists)
    leader = int(pids.read_text().split()[0])
    nonce = launched.agent_id.removeprefix("gemini-trial-")
    handle = WorkerHandle(nonce, str(leader))

    runner_b, transport_b = create()
    assert runner_b.launch(_lane()).adopted is True
    assert launches.read_text() == "x"
    assert transport_b.poll(handle) == PollResult("unknown", nonce)
    with pytest.raises(RunnerOutage, match="status-unknown"):
        runner_b.status(launched.agent_id)
    transport_b.terminate(handle)
    assert _group_alive(leader)
    assert runner_a.status(launched.agent_id) == "running"
    assert transport_b.confirm_gone(handle) is None

    runner_a.stop(launched.agent_id)
    assert not _group_alive(leader)


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8787/",
        "http://example.com:8787/",
        "http://10.0.0.1:80/",
        "https://127.0.0.1:8787/",
        "http://127.0.0.1/",
        "http://127.0.0.1:0/",
        "http://u@127.0.0.1:1/",
        "http://127.0.0.1:8787/x",
        "http://127.0.0.1:8787/?q",
        "http://127.0.0.1:8787/#f",
    ],
)
def test_neon_3_origin_must_be_loopback(trial_env: dict[str, object], origin: str) -> None:
    with pytest.raises(ValueError, match="origin"):
        replace(trial_env["ws"], origin=origin)


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8787/", "http://[::1]:9", None])
def test_neon_3_origin_reaches_worker_env_only(trial_env: dict[str, object], origin: str | None) -> None:
    ws = replace(trial_env["ws"], origin=origin)
    inv = build_invocation(ws, _lane())
    if origin is None:
        assert set(inv.env) == ENV_ALLOWLIST - {"QA_ORIGIN"}
    else:
        assert inv.env["QA_ORIGIN"] == origin
        assert all(origin not in arg for arg in inv.argv)


def test_neon_3_f1_local_process_stop_retry_after_removal_failure(process_runner) -> None:
    create, trial_env = process_runner
    parent = trial_env["tmp_path"] / "worker-parent"
    parent.mkdir()
    trial_env["ws"] = replace(trial_env["ws"], worker_root=parent / "worker")
    _write_stand_in_client(trial_env["ws"].client, trial_env["record_path"])
    runner, transport = create()
    agent_id = runner.launch(_lane()).agent_id
    _wait_for(lambda: runner.status(agent_id) == "ended")
    rec_handle = next(iter(transport._procs))

    parent.chmod(0o555)
    try:
        with pytest.raises(RunnerOutage, match="attempt-storage-unavailable"):
            runner.stop(agent_id)
    finally:
        parent.chmod(0o755)
    assert not _group_alive(int(rec_handle))

    runner.stop(agent_id)

    assert runner.collect_result(agent_id).state == "torn-down"
    assert not trial_env["ws"].worker_root.exists()
    assert transport.confirm_gone(WorkerHandle("other-nonce", rec_handle)) is None
    _write_stand_in_client(trial_env["ws"].client, trial_env["record_path"])
    next_id = runner.launch(replace(_lane(), lane_id="qa-neon-2")).agent_id
    assert next_id != agent_id
    _wait_for(lambda: runner.status(next_id) == "ended")
    runner.stop(next_id)
