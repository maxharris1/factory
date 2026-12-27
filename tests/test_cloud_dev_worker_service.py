"""Tests for deploy/orch-cloud-dev-worker.service and deploy/cloud-dev-worker-service.sh."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lib import cloud_dev, heal, health
from lib.commands import cloud_dev as cloud_dev_cmd
from lib.queue import JobRequest, SQLiteJobQueue
from tests import procs
from tests.conftest import reap_home, sandbox_env
from tests.procs import alive
from tests.test_cloud_dev import _factory, _FakePoster, _FakePublisher, _FakeRunner, _MemoryStorage
from tests.test_heal import NEVER_SEEN_CLOUD_DEV, NOW, STALE_CLOUD_DEV, WEBHOOK, component, facts, report

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy" / "orch-cloud-dev-worker.service"
SERVICE = ROOT / "deploy" / "cloud-dev-worker-service.sh"

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="bash supervisor requires POSIX")

FAKE_ORCH = """#!/usr/bin/env python3
import fcntl, json, os, signal, sys, time
from pathlib import Path

assert sys.argv[1:] == ["cloud-dev-worker"], sys.argv
seen = {k: v for k, v in os.environ.items() if k.startswith("QA_") or k == "SHARED"}
with (Path(os.environ["HOME"]) / "env-seen").open("a") as handle:
    handle.write(json.dumps(seen) + "\\n")
starts = Path(os.environ["HOME"]) / "starts"
with starts.open("a") as handle:
    handle.write(f"{os.getpid()} {os.environ.get('ORCH_DB', '')}\\n")
lock = open(os.environ["ORCH_DB"] + ".cloud-dev-worker.lock", "a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("another cloud dev worker holds this database", file=sys.stderr)
    sys.exit(1)


def on_term(*_):
    sys.exit(0)


signal.signal(signal.SIGTERM, on_term)
plan = Path(os.environ["HOME"]) / "plan"
if plan.exists():
    runs = plan.read_text().split()
    time.sleep(float(runs[min(len(starts.read_text().splitlines()), len(runs)) - 1]))
    sys.exit(1)
while True:
    time.sleep(0.2)
"""


def test_unit_contract_and_no_credentials() -> None:
    unit = UNIT.read_text(encoding="utf-8")
    assert "ExecStart=%h/.local/bin/orch cloud-dev-worker\n" in unit
    assert "Restart=always" in unit
    assert "RestartSec=5" in unit
    assert "RestartPreventExitStatus=79" in unit
    assert "Environment=PYTHONUNBUFFERED=1" in unit
    assert (
        "EnvironmentFile=-%h/.config/factory/orch-poll.env\n"
        "EnvironmentFile=-%h/.config/factory/qa-cloud.env\n"
    ) in unit
    assert "cloud-dev-worker-service.sh" in unit
    assert "webhook.env" not in unit
    text = unit.lower()
    for word in ("token=", "password", "auth.json"):
        assert word not in text, word
    assert "nothing in this repository installs, enables, or starts this unit" in text


def test_service_script_hygiene_and_lf_endings() -> None:
    raw = SERVICE.read_bytes()
    assert b"\r\n" not in raw, "shell supervisor must use LF line endings"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "orch-qa-worker" not in text
    assert "orch cloud-dev-worker" in text or '"${HOME}/.local/bin/orch" cloud-dev-worker' in text
    assert ".cloud-dev-worker.lock" in text
    assert "# factory-cloud-dev-worker" in text
    if sys.platform != "win32":
        assert os.access(SERVICE, os.X_OK), "cloud-dev-worker-service.sh must be executable"
        syntax = subprocess.run(["bash", "-n", str(SERVICE)], text=True, capture_output=True, check=False)
        assert syntax.returncode == 0, syntax.stderr


def _write_env(path: Path, text: str, mode: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _make_home(home: Path) -> Path:
    orch = home / ".local" / "bin" / "orch"
    orch.parent.mkdir(parents=True)
    orch.write_text(FAKE_ORCH, encoding="utf-8")
    orch.chmod(0o755)
    _write_env(home / ".config/factory/qa-cloud.env", "", 0o600)
    return home


_groups: dict[Path, set[int]] = {}


def _state(home: Path) -> Path:
    return home / ".local/state/factory"


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = sandbox_env(
        home,
        **{"PATH": "/usr/bin:/bin", "ORCH_CLOUD_DEV_WORKER_RESTART_SEC": "0.2", **extra},
    )
    return {
        name: value
        for name, value in env.items()
        if value != "<unset>" and (name != "ORCH_DB" or name in extra)
    }


def _service(home: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(
        ["bash", str(SERVICE), *args],
        env=_env(home, **extra),
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    _groups.setdefault(home, set()).update(
        proc.pgid for proc in procs.loops({os.environ.get(procs.TAG, "")}, home.parent)
    )
    return done


def _start_lines(home: Path) -> list[list[str]]:
    path = home / "starts"
    if not path.exists():
        return []
    return [line.split(" ", 1) for line in path.read_text().splitlines() if line.strip()]


def _starts(home: Path) -> list[int]:
    return [int(pid) for pid, _ in _start_lines(home)]


def _wait_for(predicate, seconds: float = 15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _supervisor(home: Path) -> int:
    return int((_state(home) / "cloud-dev-worker.pid").read_text().strip())


def _stop(home: Path) -> None:
    try:
        _service(home, "stop")
    finally:
        for pid in _starts(home):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        reap_home(home)
        procs.kill(_groups.pop(home, set()))


@pytest.fixture
def home(tmp_path: Path):
    home = _make_home(tmp_path / "home")
    try:
        yield home
    finally:
        _stop(home)


def _fake_crontab(tmp_path: Path, table: Path, list_status: int = 0, no_crontab: bool = False) -> Path:
    crontab = tmp_path / "crontab"
    crontab.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        f"table = Path({str(table)!r})\n"
        "if sys.argv[1:] == ['-l']:\n"
        f"    if {no_crontab} and not table.exists():\n"
        "        sys.stderr.write('no crontab for factory\\n')\n"
        "        sys.exit(1)\n"
        f"    if {list_status}:\n"
        "        sys.stderr.write('crontab: cannot open spool\\n')\n"
        f"        sys.exit({list_status})\n"
        "    sys.stdout.write(table.read_text()) if table.exists() else sys.exit(1)\n"
        "elif sys.argv[1:] == ['-']:\n"
        "    table.write_text(sys.stdin.read())\n",
        encoding="utf-8",
    )
    crontab.chmod(0o755)
    return crontab


@POSIX_ONLY
def test_start_status_ensure_restart_and_stop_drive_one_supervised_worker(home: Path) -> None:
    _write_env(home / ".config/factory/orch-poll.env", "SHARED=poll\n", 0o600)
    _write_env(home / ".config/factory/qa-cloud.env", "QA_TEST=1\nSHARED=qa\n", 0o600)

    started = _service(home, "start")
    assert started.returncode == 0, started.stderr
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    assert alive(worker) and alive(supervisor)
    assert _start_lines(home)[0][1] == str(_state(home).resolve() / "orch.db")
    seen = json.loads((home / "env-seen").read_text().splitlines()[0])
    assert seen == {"QA_TEST": "1", "SHARED": "qa"}

    again = _service(home, "start")
    assert again.returncode == 0 and "already running" in again.stdout
    assert _supervisor(home) == supervisor
    assert _service(home, "status").returncode == 0

    restarted = _service(home, "restart")
    assert restarted.returncode == 0, restarted.stderr
    _wait_for(lambda: len(_starts(home)) == 2)
    assert _service(home, "status").returncode == 0

    stopped = _service(home, "stop")
    assert stopped.returncode == 0, stopped.stderr
    assert (_state(home) / "cloud-dev-worker.stopped").exists()
    assert _service(home, "status").returncode == 3

    # ensure respects the stop hold and does not relaunch.
    assert _service(home, "ensure").returncode == 0
    assert _service(home, "status").returncode == 3
    assert len(_starts(home)) == 2


@POSIX_ONLY
def test_killed_worker_restarts_with_backoff_under_same_supervisor(home: Path) -> None:
    (home / "plan").write_text("0\n")
    assert (
        _service(
            home,
            "start",
            ORCH_CLOUD_DEV_WORKER_RESTART_MAX="0.8",
            ORCH_CLOUD_DEV_WORKER_POLL_SEC="0.1",
        ).returncode
        == 0
    )
    log = _state(home) / "cloud-dev-worker.log"
    pauses = _wait_for(
        lambda: (
            found
            if len(found := re.findall(r"restarting in (\S+)s", log.read_text())) >= 4
            else None
        )
    )
    assert pauses[:4] == ["0.2", "0.4", "0.8", "0.8"]


@POSIX_ONLY
def test_refuses_bad_env_mode_and_retired_host(home: Path) -> None:
    _write_env(home / ".config/factory/qa-cloud.env", "QA_TEST=1\n", 0o644)
    bad = _service(home, "start")
    assert bad.returncode == 78
    assert _service(home, "status").returncode == 3

    _write_env(home / ".config/factory/qa-cloud.env", "QA_TEST=1\n", 0o600)
    (home / ".config/factory/orch-retired").write_text("moved\n", encoding="utf-8")
    for cmd in ("start", "restart", "ensure"):
        refused = _service(home, cmd)
        assert refused.returncode == 79, (cmd, refused.stderr)


@POSIX_ONLY
def test_install_and_remove_autostart_manage_only_cloud_dev_marker(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "crontab.txt"
    qa_line = "*/5 * * * * /x/qa-worker-service.sh ensure >>/tmp/qa.log 2>&1 # factory-qa-worker"
    table.write_text(f"0 1 * * * keep-me\n{qa_line}\n", encoding="utf-8")
    crontab = _fake_crontab(tmp_path, table)
    marker = home / ".config/factory/cloud-dev-worker-autostart"

    for _ in range(2):
        res = _service(home, "install-autostart", ORCH_CRONTAB=str(crontab))
        assert res.returncode == 0, res.stderr
    lines = table.read_text().splitlines()
    tagged = [line for line in lines if line.endswith("# factory-cloud-dev-worker")]
    assert [line.split(" ", 1)[0] for line in tagged] == ["@reboot", "*/5"]
    assert all(
        f"{SERVICE} ensure >>{_state(home)}/cloud-dev-worker-service.log 2>&1" in line
        for line in tagged
    )
    assert lines[:2] == ["0 1 * * * keep-me", qa_line]
    assert marker.exists()

    removed = _service(home, "remove-autostart", ORCH_CRONTAB=str(crontab))
    assert removed.returncode == 0, removed.stderr
    assert table.read_text().splitlines() == ["0 1 * * * keep-me", qa_line]
    assert not marker.exists()


@POSIX_ONLY
def test_autostart_handles_empty_crontab_and_refuses_unreadable_crontab(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "new-crontab.txt"
    crontab = _fake_crontab(tmp_path, table, no_crontab=True)
    res = _service(home, "install-autostart", ORCH_CRONTAB=str(crontab))
    assert res.returncode == 0, res.stderr
    assert len(table.read_text().splitlines()) == 2

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    broken = _fake_crontab(bad_dir, table, list_status=1)
    bad = _service(home, "remove-autostart", ORCH_CRONTAB=str(broken))
    assert bad.returncode == 1
    assert len(table.read_text().splitlines()) == 2

    bad_cmd = _service(home, "bogus")
    assert bad_cmd.returncode == 2
    assert "usage" in bad_cmd.stderr


@POSIX_ONLY
def test_reboot_cron_line_reaches_ensure_after_custom_state_dir_removed(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "crontab.txt"
    table.write_text("", encoding="utf-8")
    custom = tmp_path / "custom-state"
    res = _service(
        home,
        "install-autostart",
        ORCH_CRONTAB=str(_fake_crontab(tmp_path, table)),
        ORCH_STATE_DIR=str(custom),
    )
    assert res.returncode == 0, res.stderr
    reboot = next(line for line in table.read_text().splitlines() if line.startswith("@reboot "))
    shutil.rmtree(custom, ignore_errors=True)
    (home / ".config/factory/orch-retired").write_text("moved\n", encoding="utf-8")
    env = {
        name: value
        for name, value in sandbox_env(home, PATH="/usr/bin:/bin").items()
        if name != "ORCH_STATE_DIR"
    }
    cron = subprocess.run(
        ["sh", "-c", reboot.removeprefix("@reboot ")],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert cron.returncode == 79, cron.stderr
    assert "refusing to ensure" in (_state(home) / "cloud-dev-worker-service.log").read_text()


@pytest.fixture
def run_worker(monkeypatch: pytest.MonkeyPatch):
    def run(db: Path, worker: object, *argv: str) -> int:
        monkeypatch.setattr(cloud_dev_cmd, "_runtime_config", lambda _path: None)
        monkeypatch.setattr(cloud_dev_cmd, "_build_worker", lambda *_args, **_kw: worker)
        return cloud_dev_cmd._cloud_dev_worker(["--db", str(db), *argv])

    previous = signal.getsignal(signal.SIGTERM)
    yield run
    signal.signal(signal.SIGTERM, previous)


class _Ticks:
    def __init__(self, on_tick) -> None:
        self.count = 0
        self._on_tick = on_tick

    def tick(self, *, once: bool = False) -> None:
        self.count += 1
        self._on_tick()


def _beats(db: Path) -> list[health.Heartbeat]:
    return [row for row in health.read_heartbeats(db) or () if row.component == "cloud-dev-worker"]


def test_long_running_worker_beats_its_loaded_commit_before_the_first_tick_ends(
    tmp_path: Path, run_worker
) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=time.time)
    during: list[health.Heartbeat] = []

    def tick() -> None:
        during.extend(_beats(db))
        os.kill(os.getpid(), signal.SIGTERM)

    assert run_worker(db, _Ticks(tick)) == 0

    (beat,) = during
    host = health.orch_host(health.load_machines(None))
    assert (beat.device, beat.bot, beat.pid) == (host, "", os.getpid())
    assert beat.version == health.LOADED_VERSION
    assert beat.stopped_at is None
    (last,) = _beats(db)
    assert last.stopped_at is not None


def test_once_runs_a_single_tick_and_writes_no_heartbeat(tmp_path: Path, run_worker) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=time.time)
    worker = _Ticks(lambda: None)
    assert run_worker(db, worker, "--once") == 0
    assert (worker.count, _beats(db)) == (1, [])


def test_sigterm_mid_launch_finishes_the_tick_and_the_replacement_adopts_the_run(
    tmp_path: Path, run_worker
) -> None:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=time.time)
    storage, publisher, poster = _MemoryStorage(), _FakePublisher(), _FakePoster()

    class _TermedMidLaunch(_FakeRunner):
        def launch(self, lane):
            for _ in range(2):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.01)
            return super().launch(lane)

    runner = _TermedMidLaunch()
    job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7702",
            action="plan",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=1800,
            detail=json.dumps(
                {
                    "action": "plan",
                    "source_issue": "#7702",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="cld-restart",
    )

    def worker() -> cloud_dev.CloudJobWorker:
        return cloud_dev.CloudJobWorker(
            queue,
            storage=storage,
            runners={"claude-cloud": runner},
            repo_context=lambda _repo: cloud_dev.CloudRepoContext(
                factory=_factory(), visibility="public", tracker="github"
            ),
            poster=poster,
            publisher_for=lambda _tracker: publisher,
        )

    def run_row() -> tuple[str, str]:
        with queue.connect() as conn:
            row = conn.execute(
                "SELECT state, agent_id FROM cloud_dev_runs WHERE job_id = ?", (job.id,)
            ).fetchone()
        return row["state"], row["agent_id"]

    assert run_worker(db, worker()) == 0
    assert run_row() == ("launched", "agent-1")

    prefix = cloud_dev.dev_prefix("maxharris1/factory", job.id)
    storage.objects[prefix + "handoff.md"] = (
        b"<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\nEstimate: 10\n\n- ac-1: Done.\n"
    )
    runner.statuses["agent-1"] = "ended"
    assert run_worker(db, worker(), "--once") == 0

    assert runner.launch_attempts == 1
    assert [job_id for job_id, _, _ in poster.comments] == [job.id]
    with queue.connect() as conn:
        assert conn.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()["state"] == "done"


REAL_COMMAND_ORCH = """#!{python}
import os, sys, time
from pathlib import Path

sys.path[:0] = {path!r}
from lib.commands import cloud_dev

home = Path(os.environ["HOME"])


def note(line):
    with (home / "ticks").open("a") as handle:
        handle.write(f"{{line}} {{os.getpid()}}\\n")


class Worker:
    def tick(self):
        note("begin")
        while not (home / "release").exists():
            time.sleep(0.02)
        note("end")


with (home / "starts").open("a") as handle:
    handle.write(f"{{os.getpid()}} {{os.environ['ORCH_DB']}}\\n")
cloud_dev._runtime_config = lambda _path: None
cloud_dev._build_worker = lambda *_args, **_kw: Worker()
sys.exit(cloud_dev._cloud_dev_worker(sys.argv[2:]))
"""


def _real_command(home: Path) -> Path:
    orch = home / ".local/bin/orch"
    orch.write_text(
        REAL_COMMAND_ORCH.format(python=sys.executable, path=[str(ROOT), *filter(None, sys.path)]),
        encoding="utf-8",
    )
    return orch


@POSIX_ONLY
def test_a_burst_of_sigterms_mid_tick_never_blocks_the_worker(home: Path) -> None:
    ticks = home / "ticks"
    _state(home).mkdir(parents=True)
    env = sandbox_env(home, ORCH_DB=str(_state(home) / "orch.db"))
    with subprocess.Popen([str(_real_command(home)), "cloud-dev-worker"], env=env) as worker:
        try:
            _wait_for(ticks.exists)
            for _ in range(5000):
                worker.send_signal(signal.SIGTERM)
            (home / "release").touch()
            assert worker.wait(timeout=20) == 0
        finally:
            worker.kill()
    assert ticks.read_text().splitlines() == [f"begin {worker.pid}", f"end {worker.pid}"]


@POSIX_ONLY
def test_stop_sends_the_worker_a_single_sigterm(home: Path) -> None:
    orch = home / ".local/bin/orch"
    orch.write_text(
        FAKE_ORCH.replace(
            "def on_term(*_):\n    sys.exit(0)\n",
            "def on_term(*_):\n"
            "    with (Path(os.environ['HOME']) / 'terms').open('a') as handle:\n"
            "        handle.write('term\\n')\n"
            "    signal.setitimer(signal.ITIMER_REAL, 1)\n\n\n"
            "signal.signal(signal.SIGALRM, lambda *_: sys.exit(0))\n",
        ),
        encoding="utf-8",
    )
    assert _service(home, "start").returncode == 0
    (worker,) = _wait_for(lambda: _starts(home))
    time.sleep(0.5)
    assert _service(home, "stop").returncode == 0
    assert not alive(worker)
    assert (home / "terms").read_text().splitlines() == ["term"]


@POSIX_ONLY
def test_service_restart_waits_for_the_tick_in_flight_then_replaces_the_worker(home: Path) -> None:
    _real_command(home)
    ticks = home / "ticks"

    def lines() -> list[str]:
        return ticks.read_text().splitlines() if ticks.exists() else []

    assert _service(home, "start").returncode == 0
    _wait_for(lines)
    (old,) = _starts(home)

    with ThreadPoolExecutor(1) as pool:
        restart = pool.submit(_service, home, "restart")
        try:
            _wait_for((_state(home) / "cloud-dev-worker.stopped").exists)
            time.sleep(1)
            assert alive(old) and not restart.done()
            assert lines() == [f"begin {old}"]
        finally:
            (home / "release").touch()
        assert restart.result().returncode == 0

    new = _wait_for(lambda: _starts(home)[1:])[0]
    _wait_for(lambda: f"end {new}" in lines())
    assert lines()[:3] == [f"begin {old}", f"end {old}", f"begin {new}"]
    beats = {beat.pid: beat for beat in _beats(_state(home) / "orch.db")}
    assert (beats[new].version, beats[new].stopped_at) == (health.LOADED_VERSION, None)


@POSIX_ONLY
@pytest.mark.parametrize("item", [NEVER_SEEN_CLOUD_DEV, STALE_CLOUD_DEV], ids=["never-seen", "stale"])
@pytest.mark.parametrize("stop_first", [True, False], ids=["stopped-meanwhile", "running"])
def test_self_heal_keeps_a_worker_stopped_while_it_restarts_the_poller(
    home: Path, item: dict, stop_first: bool
) -> None:
    assert _service(home, "start").returncode == 0
    _wait_for(lambda: _starts(home))
    marker = _state(home) / "cloud-dev-worker.stopped"

    def run(argv, env, log_path) -> int:
        if Path(argv[0]).name != "poller-service.sh":
            return heal.run_service(argv, env, log_path)
        if stop_first:
            assert _service(home, "stop").returncode == 0
            assert _service(home, "status").returncode == 3 and marker.exists()
        return 0

    actions = heal.heal(
        report(component("poller", bot="", version="0123456789ab"), item),
        facts=facts(), state_dir=_state(home), deploy=ROOT / "deploy", webhook=WEBHOOK,
        environ=_env(home), now=NOW, run=run,
    )

    worker = heal.load_state(_state(home) / heal.STATE_NAME, print)[item["label"]]
    if stop_first:
        assert (_service(home, "status").returncode, marker.exists(), len(_starts(home))) == (3, True, 1)
        assert (actions[-1].kind, actions[-1].reason) == (heal.SKIP, heal.HELD_STOPPED)
        assert (worker.restarted_at, worker.attempts, worker.failures) == (None, [], [])
    else:
        _wait_for(lambda: len(_starts(home)) == 2)
        assert (_service(home, "status").returncode, marker.exists()) == (0, False)
        assert (actions[-1].kind, worker.restarted_at) == (heal.RESTART, NOW)


@POSIX_ONLY
def test_only_an_operator_restart_clears_a_stop(home: Path) -> None:
    marker = _state(home) / "cloud-dev-worker.stopped"
    assert _service(home, "stop").returncode == 0

    held = _service(home, "restart", "--unless-held")
    assert (held.returncode, marker.exists(), _starts(home)) == (heal.HELD_EXIT, True, [])
    assert "held stopped" in held.stdout
    assert _service(home, "restart", "--unless-hled").returncode == 2
    assert marker.exists()

    assert _service(home, "restart").returncode == 0
    _wait_for(lambda: _starts(home))
    assert not marker.exists()
