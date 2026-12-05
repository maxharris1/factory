from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from lib import cli, eval_report, orchestrator_pull, orchestrator_runner, telemetry
from lib.commands import wait as wait_command
from lib.orchestrator_pull import claim_next, enqueue_pull_wake
from lib.orchestrator_runner import RunnerError, run_wakes
from lib.queue import JobRequest, SQLiteJobQueue
from lib.waiter import StopFlag, load_harness_command

ROOT = Path(__file__).resolve().parent.parent
UNIT = ROOT / "deploy" / "orch-orchestrator.service"

HARNESS = """\
import json, os, sys, time
root, record, code, pause, finish = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5] == "finish"
sys.path.insert(0, root)
import sqlite3
def lease():
    with sqlite3.connect(os.environ["ORCH_DB"]) as c:
        return c.execute("select lease_until from driver_inbox").fetchone()[0]
stdin = sys.stdin.read()
first = lease()
time.sleep(pause)
lease_until = [first, lease()]
with open(os.environ["ORCH_WAKE_FILE"], encoding="utf-8") as f:
    wake = json.load(f)
env = {k: v for k, v in os.environ.items() if k.startswith("ORCH_")}
with open(record, "w", encoding="utf-8") as f:
    json.dump({"env": env, "stdin": stdin, "wake": wake, "lease_until": lease_until}, f)
if finish:
    from lib import cli
    sys.exit(cli.main([
        "orchestrator", "finish", env["ORCH_WAKE_JOB_ID"], "--token", env["ORCH_WAKE_LEASE_TOKEN"],
        "--db", env["ORCH_DB"], "--harness", "codex", "--tokens-in", "10", "--tokens-out", "5",
        "--cost-usd", "1.5", "--result", "harness done",
    ]))
sys.exit(code)
"""


def paid_wake(tmp_path):
    db = tmp_path / "spend.db"
    queue = SQLiteJobQueue(db, clock=lambda: 100)
    job = queue.enqueue(JobRequest("example/repo", "42", "clarify", "grok", "5", 60), dedupe_key="retry")
    queue.claim("grok")
    queue.finish(job.id, owner="grok", handoff_comment_id="pull:spend")
    with queue.connect() as c:
        enqueue_pull_wake(c, job, "spend", now=100)
    return db, job


def harness_config(tmp_path, *, code=0, pause=0.0, finish=False):
    script = tmp_path / "harness.py"
    script.write_text(HARNESS, encoding="utf-8")
    record = tmp_path / "record.json"
    command = [sys.executable, str(script), str(ROOT), str(record), str(code), str(pause),
               "finish" if finish else "exit"]
    config = tmp_path / "waiter-orchestrator.yml"
    config.write_text(json.dumps({"bot": "orchestrator", "command": command}), encoding="utf-8")
    config.chmod(0o600)
    return config, record


def unit_argv():
    unit = UNIT.read_text(encoding="utf-8")
    exec_start = next(line.split("=", 1)[1] for line in unit.splitlines() if line.startswith("ExecStart="))
    return shlex.split(exec_start)[1:]


def run_unit(db, config, *extra):
    stderr = io.StringIO()
    with patch.object(wait_command, "_retired", return_value=None), contextlib.redirect_stderr(stderr):
        code = cli.main([*unit_argv(), "--db", str(db), "--harness-config", str(config), "--once", *extra])
    return code, stderr.getvalue()


def inbox_row(db):
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        return c.execute("select pull_state, result from driver_inbox").fetchone()


def test_shipped_unit_delivers_wake_to_harness(tmp_path):
    db, job = paid_wake(tmp_path)
    config, record = harness_config(tmp_path)
    code, stderr = run_unit(db, config)
    assert code == 0, stderr
    assert inbox_row(db)["pull_state"] == "done"
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["env"]["ORCH_WAKE_JOB_ID"] == job.id
    assert seen["env"]["ORCH_DB"] == str(db)
    assert seen["wake"]["job_id"] == job.id
    assert seen["wake"]["lease_token"] == seen["env"]["ORCH_WAKE_LEASE_TOKEN"]
    assert "skills/factory/orchestrator/SKILL.md" in seen["stdin"]
    assert "orch orchestrator finish" in seen["stdin"]
    assert job.id in stderr


def test_failed_harness_releases_wake_for_retry(tmp_path):
    db, job = paid_wake(tmp_path)
    config, _ = harness_config(tmp_path, code=3)
    code, stderr = run_unit(db, config)
    assert code == 0, stderr
    assert inbox_row(db)["pull_state"] == "queued"
    again = claim_next(db, claimer="other")
    assert again is not None and again.job_id == job.id


def test_harness_finish_records_spend_once(tmp_path):
    db, job = paid_wake(tmp_path)
    config, record = harness_config(tmp_path, finish=True)
    code, stderr = run_unit(db, config)
    assert code == 0, stderr
    row = inbox_row(db)
    assert (row["pull_state"], row["result"]) == ("done", "harness done")
    run_id = json.loads(record.read_text(encoding="utf-8"))["wake"]["run_id"]
    with sqlite3.connect(db) as c:
        spend = c.execute(
            "select bot, harness, cost_usd from job_telemetry where parent_job_id = ?", (job.id,)
        ).fetchall()
        attempt = c.execute("select job_id from job_telemetry where parent_job_id = ?", (job.id,)).fetchall()
        worker = c.execute("select * from job_telemetry where job_id = ?", (job.id,)).fetchall()
    assert spend == [("orchestrator", "codex", 1.5)]
    assert attempt == [(run_id,)]
    assert worker == []


def test_runner_renews_lease_while_harness_runs(tmp_path):
    db, _ = paid_wake(tmp_path)
    config, record = harness_config(tmp_path, pause=2.6)
    code, stderr = run_unit(db, config, "--lease-seconds", "6")
    assert code == 0, stderr
    seen = json.loads(record.read_text(encoding="utf-8"))
    first, last = seen["lease_until"]
    assert last > first
    assert inbox_row(db)["pull_state"] == "done"


def test_once_with_empty_inbox_returns_without_harness(tmp_path):
    db, job = paid_wake(tmp_path)
    claim_next(db, claimer="other")
    config, record = harness_config(tmp_path)
    code, stderr = run_unit(db, config)
    assert code == 0, stderr
    assert not record.exists()


def test_harness_config_needs_autostart(tmp_path):
    db, _ = paid_wake(tmp_path)
    config, _ = harness_config(tmp_path)
    with patch.object(wait_command, "_retired", return_value=None), contextlib.redirect_stderr(io.StringIO()):
        code = cli.main(["wait", "orchestrator", "--db", str(db), "--harness-config", str(config), "--once"])
    assert code == 2


def test_autostart_refuses_missing_harness_config(tmp_path):
    db, _ = paid_wake(tmp_path)
    with patch.object(wait_command, "_retired", return_value=None), contextlib.redirect_stderr(io.StringIO()):
        code = cli.main(["wait", "orchestrator", "--autostart", "--db", str(db),
                         "--harness-config", str(tmp_path / "missing.yml"), "--once"])
    assert code == 2
    assert inbox_row(db)["pull_state"] == "queued"


def test_stopping_the_runner_ends_the_harness_and_requeues_its_wake(tmp_path):
    db, job = paid_wake(tmp_path)
    config, record = harness_config(tmp_path, pause=30.0)
    stop = StopFlag()
    threading.Timer(1.0, stop.set).start()
    started = time.monotonic()
    run_wakes(
        db,
        load_harness_command(config, "orchestrator").command,
        claimer="orch",
        lease_seconds=300,
        poll_seconds=0.1,
        once=True,
        stop=stop,
        log=lambda _line: None,
    )
    assert time.monotonic() - started < 20
    assert not record.exists()
    assert inbox_row(db)["pull_state"] == "queued"
    assert claim_next(db, claimer="next-runner") is not None


STUB = """\
import json, os, sqlite3, sys, threading, time
from pathlib import Path
config = json.loads(Path(__file__).with_name("stub.json").read_text(encoding="utf-8"))
threading.Timer(config["timeout"], os._exit, (97,)).start()
out = sys.stdout.buffer
def emit(events):
    for event in events:
        out.write((json.dumps(event) + "\\n").encode())
    out.flush()
def expand(events):
    text = json.dumps(events)
    for name in ("ORCH_WAKE_LEASE_TOKEN", "FACTORY_TEST_API_KEY"):
        text = text.replace("$" + name, os.environ.get(name, ""))
    return json.loads(text)
with open(os.environ["ORCH_WAKE_FILE"], encoding="utf-8") as f:
    run_id = json.load(f)["run_id"]
state = Path(os.environ["ORCH_DB"]).parent / "telemetry-orchestrator" / run_id
def row():
    with sqlite3.connect(os.environ["ORCH_DB"]) as c:
        c.row_factory = sqlite3.Row
        try:
            found = c.execute("select * from job_telemetry where job_id = ?", (run_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return dict(found) if found is not None else None
def replay_kinds():
    try:
        lines = (state / "stream.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [json.loads(line)["kind"] for line in lines]
def poll(ready):
    deadline = time.monotonic() + config["timeout"] / 2
    while time.monotonic() < deadline:
        seen = ready()
        if seen:
            return seen
        time.sleep(0.05)
    return None
emit(expand(config.get("before", [])))
if config.get("big"):
    filler = (json.dumps({"type": "system", "subtype": "filler", "pad": "x" * 1000}) + "\\n").encode()
    for _ in range(1600):
        out.write(filler)
    out.write(b'{"type": "system", "pad": "' + b"y" * (1024 * 1024 + 10) + b'"}\\n')
    out.flush()
stdin = sys.stdin.read()
finish = None
if "finish" in config:
    finish = [os.environ["ORCH_WAKE_JOB_ID"], "--token", os.environ["ORCH_WAKE_LEASE_TOKEN"],
              "--db", os.environ["ORCH_DB"], *config["finish"]]
if "documented_finish" in config:
    finish = [os.path.expandvars(arg) for arg in config["documented_finish"]]
if finish is not None:
    import contextlib
    sys.path.insert(0, config["root"])
    from lib import cli
    with contextlib.redirect_stdout(sys.stderr):
        cli.main(["orchestrator", "finish", *finish])
seen = {}
if config.get("watch_live"):
    seen["live"] = poll(lambda: (r := row()) and r["finished_at"] is None and r["live_activity"] and r)
    seen["replay"] = poll(lambda: "tool_start" in replay_kinds() and replay_kinds())
if config.get("quiet"):
    first = poll(row)
    time.sleep(config["quiet"])
    seen["updated_at"] = [first and first["updated_at"], (row() or {}).get("updated_at")]
time.sleep(config.get("pause", 0))
emit(expand(config.get("after", [])))
env = {k: v for k, v in os.environ.items() if k.startswith(("ORCH_", "FACTORY_"))}
Path(config["record"]).write_text(json.dumps({"argv": sys.argv[1:], "stdin": stdin, "env": env, "seen": seen}),
                                  encoding="utf-8")
out.flush()
os._exit(config.get("exit", 0))
"""

USAGE = {"input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 200}
INIT = {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "s"}
TOOL = {"type": "assistant", "message": {"id": "m1", "content": [
    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "orch status"}}]}}
RESULT = {"type": "result", "subtype": "success", "result": "wake handled", "usage": USAGE}
PRICED = {**RESULT, "total_cost_usd": 0.25}
SECRET = "zq-synthetic-secret-8f3a1c7d"


@pytest.fixture
def telemetry_env(monkeypatch):
    for name in ("ORCH_TELEMETRY", "ORCH_JOB_STATE_DIR", "ORCH_REPLAY_ROOT"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def stub_config(tmp_path, *, missing=False, **stub):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "claude"
    script.write_text(f"#!{sys.executable}\n" + STUB, encoding="utf-8")
    script.chmod(0o755)
    record = tmp_path / "stub-record.json"
    (bin_dir / "stub.json").write_text(json.dumps({"record": str(record), "root": str(ROOT), "timeout": 20, **stub}), encoding="utf-8")
    command = [str(tmp_path / "missing" / "claude") if missing else str(script), "-p"]
    config = tmp_path / "waiter-orchestrator.yml"
    config.write_text(json.dumps({"bot": "orchestrator", "command": command}), encoding="utf-8")
    config.chmod(0o600)
    return load_harness_command(config, "orchestrator").command, record


def deliver(db, command, *, lease_seconds=300.0, stop=None):
    lines = []
    run_wakes(db, command, claimer="orch", lease_seconds=lease_seconds, poll_seconds=0.1, once=True,
              stop=stop or StopFlag(), log=lines.append)
    return lines


def telemetry_rows(db):
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute("select * from job_telemetry")]
        except sqlite3.OperationalError:
            return []


def test_wake_session_streams_live_row_and_replay(tmp_path, telemetry_env):
    db, job = paid_wake(tmp_path)
    inherited = tmp_path / "enclosing-job-state"
    inherited.mkdir()
    telemetry_env.setenv("ORCH_JOB_STATE_DIR", str(inherited))
    command, record = stub_config(tmp_path, before=[INIT, TOOL], watch_live=True, after=[RESULT])
    deliver(db, command)
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert "-p" in seen["argv"] and "stream-json" in seen["argv"]
    assert "ORCH_JOB_STATE_DIR" not in seen["env"]
    live = seen["seen"]["live"]
    assert live is not None, "harness saw no live row before exit"
    assert live["parent_job_id"] == job.id and live["exit_code"] is None
    assert "tool_start" in (seen["seen"]["replay"] or [])
    assert list(inherited.iterdir()) == []
    assert (db.parent / "telemetry-orchestrator" / live["job_id"] / "stream.jsonl").exists()


def test_wake_session_finished_row(tmp_path, telemetry_env):
    db, job = paid_wake(tmp_path)
    command, _ = stub_config(tmp_path, before=[INIT, TOOL], after=[RESULT])
    deliver(db, command)
    assert inbox_row(db)["pull_state"] == "done"
    [row] = telemetry_rows(db)
    assert (row["exit_code"], row["parent_job_id"], row["repo"], row["bot"], row["harness"]) == (
        0, job.id, "example/repo", "orchestrator", "claude")
    assert row["finished_at"] is not None
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (1100, 1000, 200)


def test_wake_session_reads_large_output_before_stdin(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    prompt = orchestrator_runner.PROMPT + "#" * (256 * 1024) + "\n"
    telemetry_env.setattr(orchestrator_runner, "PROMPT", prompt)
    command, record = stub_config(tmp_path, big=True, after=[RESULT])
    deliver(db, command)
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["stdin"] == prompt
    assert inbox_row(db)["pull_state"] == "done"
    [row] = telemetry_rows(db)
    assert row["exit_code"] == 0
    assert (row["tokens_in"], row["tokens_out"]) == (1100, 200)


def test_wake_session_scrubs_lease_token_and_secret(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    telemetry_env.setenv("FACTORY_TEST_API_KEY", SECRET)
    leaky = {"type": "assistant", "message": {"id": "m2", "content": [
        {"type": "text", "text": "token $ORCH_WAKE_LEASE_TOKEN key $FACTORY_TEST_API_KEY"},
        {"type": "tool_use", "id": "t2", "name": "Bash",
         "input": {"command": "curl -H $ORCH_WAKE_LEASE_TOKEN -u $FACTORY_TEST_API_KEY"}}]}}
    command, record = stub_config(tmp_path, before=[INIT, leaky], after=[RESULT])
    deliver(db, command)
    seen = json.loads(record.read_text(encoding="utf-8"))
    token = seen["env"]["ORCH_WAKE_LEASE_TOKEN"]
    [row] = telemetry_rows(db)
    replay = (db.parent / "telemetry-orchestrator" / row["job_id"] / "stream.jsonl").read_text(encoding="utf-8")
    assert "tool_start" in replay
    for text in [*(str(v) for v in row.values()), replay]:
        assert token not in text and SECRET not in text


@pytest.mark.parametrize("mode", ["counters", "off"])
def test_wake_session_counters_and_off(tmp_path, telemetry_env, capfd, mode):
    db, _ = paid_wake(tmp_path)
    telemetry_env.setenv("ORCH_TELEMETRY", mode)
    command, record = stub_config(tmp_path, before=[INIT, TOOL], after=[RESULT])
    deliver(db, command)
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert inbox_row(db)["pull_state"] == "done"
    rows = telemetry_rows(db)
    if mode == "off":
        assert rows == []
        assert seen["argv"] == ["-p"]
        assert '"wake handled"' in capfd.readouterr().out
        return
    [row] = rows
    assert (row["tokens_in"], row["tokens_out"]) == (1100, 200)
    assert row["live_activity"] is None
    assert not (db.parent / "telemetry-orchestrator" / row["job_id"] / "stream.jsonl").exists()


def test_wake_session_flushes_after_failed_heartbeat(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    beats = []
    def refused(*args, **kwargs):
        beats.append(args)
        return False
    telemetry_env.setattr(orchestrator_pull, "heartbeat_wake", refused)
    flushes = []
    flush = telemetry.Session.flush
    def counted(self):
        flushes.append(time.monotonic())
        flush(self)
    telemetry_env.setattr(telemetry.Session, "flush", counted)
    command, record = stub_config(tmp_path, quiet=4.0)
    deliver(db, command, lease_seconds=5)
    first, last = json.loads(record.read_text(encoding="utf-8"))["seen"]["updated_at"]
    assert len(beats) == 1
    assert len(flushes) >= 3, "no cadence flush after the failed heartbeat"
    assert first is not None and last - first > 5 / 3


def test_lease_outlives_output_drain(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    holder = "import subprocess, sys; sys.stdin.read(); subprocess.Popen(['sleep', '6'], stderr=subprocess.DEVNULL)"
    lines = deliver(db, [sys.executable, "-c", holder], lease_seconds=5)
    assert inbox_row(db)["pull_state"] == "done"
    assert claim_next(db, claimer="next") is None
    assert any(line.endswith("harness exited 0, done") for line in lines)


@pytest.mark.parametrize("held", [True, False])
def test_output_drain_flushes_on_lease_cadence(tmp_path, telemetry_env, held):
    db, _ = paid_wake(tmp_path)
    telemetry_env.setenv("ORCH_TELEMETRY", "counters")
    events = []
    heartbeat = orchestrator_pull.heartbeat_wake
    def beat(*args, **kwargs):
        events.append("beat")
        return heartbeat(*args, **kwargs) if held else False
    telemetry_env.setattr(orchestrator_pull, "heartbeat_wake", beat)
    flush = telemetry.Session.flush
    def counted(self):
        events.append("flush")
        flush(self)
    telemetry_env.setattr(telemetry.Session, "flush", counted)
    holder = "import subprocess, sys; sys.stdin.read(); subprocess.Popen(['sleep', '6'], stderr=subprocess.DEVNULL)"
    deliver(db, [sys.executable, "-c", holder], lease_seconds=5)
    assert events[0] == "flush"
    assert events.count("flush") >= 4, f"drain skipped cadence flushes: {events}"


def test_reader_start_failure_ends_harness_and_releases(tmp_path, telemetry_env):
    db, job = paid_wake(tmp_path)
    children = []
    popen = subprocess.Popen
    def tracked(*args, **kwargs):
        children.append(popen(*args, **kwargs))
        return children[-1]
    def refused(self):
        raise RuntimeError("can't start new thread")
    telemetry_env.setattr(orchestrator_runner.subprocess, "Popen", tracked)
    telemetry_env.setattr(threading.Thread, "start", refused)
    command, record = stub_config(tmp_path, before=[INIT], after=[RESULT])
    try:
        with pytest.raises(RunnerError):
            deliver(db, command)
        [child] = children
        assert child.poll() is not None
        assert inbox_row(db)["pull_state"] == "queued"
        [row] = telemetry_rows(db)
        assert row["finished_at"] is not None
        assert list(Path(tempfile.gettempdir()).glob(f"orch-wake-{job.id}-*")) == []
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_reader_failure_keeps_draining_harness_output(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    def broken(self, stream):
        raise RuntimeError("consume broke")
    telemetry_env.setattr(telemetry.Session, "consume", broken)
    command, record = stub_config(tmp_path, big=True, after=[RESULT], timeout=5)
    deliver(db, command)
    assert record.exists()
    assert inbox_row(db)["pull_state"] == "done"
    [row] = telemetry_rows(db)
    assert row["exit_code"] == 0


def test_stopping_the_runner_records_stop_row(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    command, record = stub_config(tmp_path, before=[INIT, TOOL], pause=30)
    stop = StopFlag()
    threading.Timer(1.0, stop.set).start()
    deliver(db, command, stop=stop)
    assert not record.exists()
    assert inbox_row(db)["pull_state"] == "queued"
    [row] = telemetry_rows(db)
    assert row["exit_code"] == 128 + signal.SIGTERM
    assert row["finished_at"] is not None


def test_graceful_stop_flushes_on_lease_cadence(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    telemetry_env.setenv("ORCH_TELEMETRY", "counters")
    events = []
    flush, finish = telemetry.Session.flush, telemetry.Session.finish
    def flushed(self):
        events.append(("flush", time.monotonic()))
        flush(self)
    def finished(self, code):
        events.append(("finish", time.monotonic()))
        finish(self, code)
    telemetry_env.setattr(telemetry.Session, "flush", flushed)
    telemetry_env.setattr(telemetry.Session, "finish", finished)
    slow = ("import signal, sys, time; signal.signal(signal.SIGTERM, lambda *_: (time.sleep(4), sys.exit(143)));"
            " sys.stdin.read(); time.sleep(30)")
    stop = StopFlag()
    threading.Timer(0.5, stop.set).start()
    deliver(db, [sys.executable, "-c", slow], lease_seconds=5, stop=stop)
    assert inbox_row(db)["pull_state"] == "queued"
    [(_, ended)] = [e for e in events if e[0] == "finish"]
    stopping = [t for kind, t in events if kind == "flush" and t < ended][1:]
    assert len(stopping) >= 2, f"no cadence flush while the harness ended: {events}"


def test_missing_binary_records_127_and_releases(tmp_path, telemetry_env):
    db, _ = paid_wake(tmp_path)
    command, _ = stub_config(tmp_path, missing=True)
    with pytest.raises(RunnerError):
        deliver(db, command)
    assert inbox_row(db)["pull_state"] == "queued"
    [row] = telemetry_rows(db)
    assert (row["exit_code"], row["exit_reason"]) == (127, "could not start (exit 127)")


def test_telemetry_start_failure_falls_back_to_passthrough(tmp_path, telemetry_env):
    db, job = paid_wake(tmp_path)
    def broken(*args, **kwargs):
        raise RuntimeError("no session")
    telemetry_env.setattr(telemetry.Session, "__init__", broken)
    command, record = stub_config(tmp_path, before=[INIT], after=[RESULT])
    lines = deliver(db, command)
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["argv"] == ["-p"]
    assert inbox_row(db)["pull_state"] == "done"
    assert any(line.startswith("telemetry: off for this run") for line in lines)
    assert list(Path(tempfile.gettempdir()).glob(f"orch-wake-{job.id}-*")) == []


FINISH = ["--harness", "claude", "--tokens-in", "10", "--tokens-out", "5", "--cost-usd", "1.5",
          "--result", "harness done"]
USAGE_KEYS = ("tokens_in", "tokens_cached", "tokens_out", "cost_usd", "tokens_unknown")
EXPLICIT = {"tokens_in": 10, "tokens_out": 5, "cost_usd": 1.5}


def spend(db):
    with sqlite3.connect(db) as c:
        tables = {str(r[0]) for r in c.execute("select name from sqlite_master where type = 'table'")}
        productive, wasted, _ = eval_report._spend_split(c, tables, eval_report.MetricWindow())
    return productive, wasted


@pytest.mark.parametrize(
    ("stub", "usage", "explicit", "productive", "result"),
    [
        ({"before": [INIT, TOOL], "finish": FINISH, "after": [PRICED]}, (1100, 1000, 200, 0.25, 0), EXPLICIT,
         0.25, "harness done"),
        ({"before": [INIT, TOOL], "finish": FINISH}, (10, 0, 5, 1.5, 0), EXPLICIT, 1.5, "harness done"),
        ({"before": [INIT, TOOL], "after": [PRICED]}, (1100, 1000, 200, 0.25, 0), None, 0.25, "runner exited 0"),
    ],
    ids=["finish-before-eof", "explicit-only", "parsed-only"],
)
def test_wake_spend_reconciles_parsed_and_explicit_usage(
    tmp_path, telemetry_env, stub, usage, explicit, productive, result
):
    db, job = paid_wake(tmp_path)
    command, _ = stub_config(tmp_path, **stub)
    deliver(db, command)
    [row] = telemetry_rows(db)
    assert (row["parent_job_id"], row["bot"], row["harness"]) == (job.id, "orchestrator", "claude")
    assert row["job_id"] != job.id
    assert tuple(row[k] for k in USAGE_KEYS) == usage
    stored = row["explicit_usage"] and json.loads(row["explicit_usage"])
    assert (stored and {k: stored[k] for k in EXPLICIT}) == explicit
    assert spend(db) == (productive, 0.0)
    assert tuple(inbox_row(db)) == ("done", result)


SKILL_FILE = ROOT / "skills" / "factory" / "orchestrator" / "SKILL.md"
DOCUMENTED_FINISH = re.compile(r'orch orchestrator finish "\$ORCH_WAKE_JOB_ID"[^`\n]*')
FILLED = {"<outcome>": "outcome", "<harness>": "claude", "<in>": "1100", "<cached>": "1000", "<out>": "200",
          "<usd>": "0.25"}


def documented_finish(text):
    [line] = DOCUMENTED_FINISH.findall(text)
    args = shlex.split(line)[3:]
    assert set(FILLED) <= set(args)
    return [FILLED.get(arg, arg) for arg in args]


@pytest.mark.parametrize("source", ["prompt", "skill"])
@pytest.mark.parametrize("mode", ["off", "on"])
def test_documented_autostart_finish_records_spend_once(tmp_path, telemetry_env, source, mode):
    if mode == "off":
        telemetry_env.setenv("ORCH_TELEMETRY", "off")
    text = orchestrator_runner.PROMPT if source == "prompt" else SKILL_FILE.read_text(encoding="utf-8")
    db, job = paid_wake(tmp_path)
    command, _ = stub_config(tmp_path, before=[PRICED], documented_finish=documented_finish(text))
    deliver(db, command)
    assert inbox_row(db)["pull_state"] == "done"
    [row] = telemetry_rows(db)
    assert row["parent_job_id"] == job.id
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"], row["cost_usd"]) == (1100, 1000, 200, 0.25)
    assert spend(db) == (0.25, 0.0)


def test_failed_wake_retry_writes_two_attempt_rows(tmp_path, telemetry_env):
    db, job = paid_wake(tmp_path)
    worker = {"job_id": job.id, "bot": "grok", "harness": "grok", "repo": "example/repo", "started_at": 50.0,
              "updated_at": 90.0, "finished_at": 90.0, "elapsed_seconds": 40.0, "events": 3, "turns": 1,
              "tool_calls": "{}", "files_touched": 0, "commands": 0, "test_runs": 0, "tokens_in": 0,
              "tokens_cached": 0, "tokens_out": 0, "tokens_unknown": 1, "cost_usd": 0.75, "cost_estimated": 0,
              "exit_code": 0, "steps": "[]"}
    with sqlite3.connect(db) as c:
        telemetry.ensure_table(c)
        c.execute(f"insert into job_telemetry ({', '.join(worker)}) values ({', '.join('?' for _ in worker)})",
                  tuple(worker.values()))
    [snapshot] = telemetry_rows(db)

    command, _ = stub_config(tmp_path, before=[INIT], after=[PRICED], exit=1)
    deliver(db, command)
    assert inbox_row(db)["pull_state"] == "queued"
    command, _ = stub_config(tmp_path, before=[INIT], after=[PRICED])
    deliver(db, command)

    rows = {r["job_id"]: r for r in telemetry_rows(db)}
    attempts = [r for r in rows.values() if r["parent_job_id"] == job.id]
    assert len(attempts) == 2 and job.id not in {r["job_id"] for r in attempts}
    assert sorted(r["exit_code"] for r in attempts) == [0, 1]
    assert sum(r["cost_usd"] for r in attempts) == 0.5
    assert rows[job.id] == snapshot
    with sqlite3.connect(db) as c:
        assert c.execute("select pull_state, pull_attempts from driver_inbox").fetchone() == ("done", 2)
    assert sum(spend(db)) == 0.75 + 0.5
