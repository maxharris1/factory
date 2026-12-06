import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import MappingProxyType

import pytest

from lib import dashboard_usage, usage_readings
from lib.dashboard_pages import backlog, inbox

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "qa-dashboard-lane.py"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def ready_url(process: subprocess.Popen[str], timeout: float = 30, before: list[str] | None = None) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = process.stdout.readline()
        if line.startswith("ready: "):
            return line.removeprefix("ready: ").strip()
        if before is not None:
            before.append(line.strip())
        if not line and process.poll() is not None:
            raise AssertionError(f"lane exited {process.returncode}: {process.stderr.read()}")
    raise AssertionError("lane never printed ready:")


def boot(tmp_path: Path, port: int, pack: Path | None = None, **extra: str) -> subprocess.Popen[str]:
    env = {**os.environ, "QA_LANE_DIR": str(tmp_path / "lane"), "QA_LANE_PORT": str(port), **extra}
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


def _question_order(url: str) -> tuple[float, list[str]]:
    with urllib.request.urlopen(url, timeout=5) as response:
        status = json.load(response)
    order = {kind.heading: [inbox.row_key(row) for row in rows] for kind, rows in inbox.groups(status)}
    return status["generated_at_epoch"], order["A question for you"]


def test_the_default_boot_serves_the_inbox_order_site_on_the_dashboard_origin(tmp_path: Path) -> None:
    initial = ["acme/app#4", "acme/app#78", "acme/app#2", "acme/app#1", "acme/app#8", "acme/app#9"]
    polled = ["acme/app#78", "acme/app#1", "acme/app#2", "acme/app#8", "acme/app#4", "acme/app#9"]
    process = boot(tmp_path, free_port(), QA_LANE_POLL_SECONDS="1")
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        page = f"{url}inbox-order/inbox.html"
        assert f"inbox order: {page}" in before
        with urllib.request.urlopen(f"{url}status.json", timeout=5) as response:
            seeded = json.load(response)
        assert {row["repo"] for row in seeded["tickets"]} == {"maxharris1/factory"}
        status = page.replace("inbox.html", "status.json")
        for _load in range(2):
            with urllib.request.urlopen(page, timeout=5) as response:
                html = response.read().decode()
            question = html.split('aria-label="A question for you"', 1)[1].split("</section>", 1)[0]
            assert re.findall(r'data-key="([^"]*)"', question) == initial
            loaded_at, order = _question_order(status)
            assert order == initial
            deadline = time.monotonic() + 10
            while order != polled and time.monotonic() < deadline:
                time.sleep(0.2)
                polled_at, order = _question_order(status)
            assert order == polled
            assert polled_at > loaded_at
    finally:
        process.kill()
        process.wait(timeout=10)


def test_the_lane_seeds_stale_cursor_weekly_usage_for_efficiency_and_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = boot(tmp_path, free_port())
    try:
        url = ready_url(process)
        with urllib.request.urlopen(url + "status.json", timeout=5) as response:
            assert response.status == 200
            status = json.load(response)
        [cursor] = [entry for entry in status["usage"]["accounts"] if entry["account"] == "cursor-default"]
        assert cursor["harness"] == "cursor"
        assert cursor["state"] == "stale"
        assert cursor["source"] == "usage record"
        assert cursor["seven_day"]["state"] == "stale"
        assert cursor["seven_day"]["used"] == 0.64
        assert cursor["seven_day"]["resets_at"] > status["generated_at_epoch"]
        assert cursor["age_seconds"] > usage_readings.STALE_SECONDS

        with urllib.request.urlopen(url + "efficiency.html", timeout=5) as response:
            assert response.status == 200
            page = response.read().decode()
        desktop = page.split('<table class="ef-usage">', 1)[1].split("</table>", 1)[0]
        phone = page.split('<div class="ef-accts">', 1)[1].split('<p class="ef-hnote-ph">', 1)[0]
        assert "64% used · stale, read 1d 1h ago" in desktop
        assert "64% used · stale, read 1d 1h ago" in phone

        chip = re.search(r'<a class="uchip" id="usage-chip"[^>]*>.*?</a>', page, flags=re.DOTALL)
        assert chip is not None
        assert " hidden>" not in chip.group(0)
        assert '<span class="uc-name cursor">cursor</span><span class="uc-stale">64% used · stale 1d 1h</span>' in chip.group(0)

        monkeypatch.setattr(dashboard_usage, "NOT_TRACKED", MappingProxyType({}))
        reading = usage_readings.Reading(
            "seven_day",
            cursor["seven_day"]["used"],
            cursor["seven_day"]["resets_at"],
            cursor["seven_day"]["observed_at"],
        )
        window = dashboard_usage._window(reading, status["generated_at_epoch"], "cursor")
        assert window["state"] == "stale"
        assert window["used"] == 0.64
    finally:
        process.kill()
        process.wait(timeout=10)
