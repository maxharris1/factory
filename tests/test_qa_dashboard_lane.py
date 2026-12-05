import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from lib.dashboard_pages import backlog

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "qa-dashboard-lane.py"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def ready_url(process: subprocess.Popen[str], timeout: float = 30) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = process.stdout.readline()
        if line.startswith("ready: "):
            return line.removeprefix("ready: ").strip()
        if not line and process.poll() is not None:
            raise AssertionError(f"lane exited {process.returncode}: {process.stderr.read()}")
    raise AssertionError("lane never printed ready:")


def boot(tmp_path: Path, port: int, pack: Path | None = None) -> subprocess.Popen[str]:
    env = {**os.environ, "QA_LANE_DIR": str(tmp_path / "lane"), "QA_LANE_PORT": str(port)}
    env.pop("ORCH_DB", None)
    env.pop("QA_LANE_PACK", None)
    if pack is not None:
        env["QA_LANE_PACK"] = str(pack)
    return subprocess.Popen(
        [sys.executable, str(SCRIPT)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_the_lane_serves_a_seeded_dashboard_on_loopback(tmp_path: Path) -> None:
    port = free_port()
    for _boot in range(2):
        process = boot(tmp_path, port)
        try:
            url = ready_url(process)
            assert url == f"http://127.0.0.1:{port}/"
            with urllib.request.urlopen(url, timeout=5) as response:
                assert response.status == 200
            with urllib.request.urlopen(url + "status.json", timeout=5) as response:
                assert response.status == 200
                status = json.load(response)
            groups = status["queue"]["by_recipient_action"]
            assert {group["action"] for group in groups} >= {"build", "review", "plan"}
            assert sum(group["queued"] for group in groups) == 3
            with urllib.request.urlopen(url + "tickets.json", timeout=5) as response:
                assert response.status == 200
                records = json.load(response)["tickets"]
            in_flight, shipped, stopped = (records[f"maxharris1/factory#{n}"] for n in ("4", "5", "6"))
            assert [visit["state"] for visit in in_flight["visits"]] == [
                "intake", "questions", "building", "review", "fixing"]
            (review,) = (visit for visit in in_flight["visits"] if visit["state"] == "review")
            assert [job["verdict"] for job in review["jobs"]] == ["9000000004"]
            assert (in_flight["shipped"], in_flight["stopped"]) == (None, None)
            assert shipped["shipped"] is not None
            (ship,) = (visit for visit in shipped["visits"] if visit["state"] == "ship")
            assert [(job["action"], job["qa"]) for job in ship["jobs"]] == [("qa", {
                "runner": "cursor-cloud", "state": "reported", "result": "PASS",
                "run": ["0123456789abcdef", "0123456789abcdef"], "evidence": "present", "comment": "9000000005",
                "pr": None,
            })]
            assert stopped["stopped"] is not None
            with urllib.request.urlopen(url + "evals.json", timeout=5) as response:
                assert len(json.load(response)["weeks"]) == 5
            with urllib.request.urlopen(url + "report.html", timeout=5) as response:
                assert "No weekly report yet." not in response.read().decode()
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.2", port)) != 0
        finally:
            process.kill()
            process.wait(timeout=10)


def test_the_lane_serves_a_pack_when_asked(tmp_path: Path) -> None:
    pack = ROOT / "tests" / "fixtures" / "dashboard_backlog" / "status.json"
    process = boot(tmp_path, free_port(), pack)
    try:
        url = ready_url(process)
        with urllib.request.urlopen(url + "backlog.html", timeout=5) as response:
            assert response.status == 200
            page = response.read().decode()
            assert page.count('<li class="gate"') == backlog.GATE_LIMIT == 10
            assert 'data-action="show-all"' in page
        with urllib.request.urlopen(url + "status.json", timeout=5) as response:
            assert json.load(response)["feeder"]["waiting_blocked"] == 14
    finally:
        process.kill()
        process.wait(timeout=10)
