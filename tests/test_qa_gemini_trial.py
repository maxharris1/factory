from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_fixture_db
from lib.harnesses.gemini import AUTH_OVERRIDES
from lib.qa_runners import Lane, registered
from lib.qa_runners.gemini_trial import (
    ENV_ALLOWLIST,
    NEON_LOW,
    TrialWorkspace,
    build_invocation,
    run_arm,
)
from scripts import qa_dashboard_reset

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


def _write_stand_in_client(path: Path, record_path: Path, *, reported_model: str | None = NEON_LOW) -> Path:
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
        "}\n"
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
    os.chmod(target, 0o755)
    return ctx["ws"], _lane(), ctx["caller_env"]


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
    ("checkout-writable", lambda c: _make_writable(c, c["ws"].checkout), "isolation-missing"),
    ("checkout-git-writable", lambda c: _make_writable(c, c["ws"].checkout / ".git"), "isolation-missing"),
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
