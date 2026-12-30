import http.client
import importlib.util
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from html import unescape
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

import pytest

from lib import dashboard_usage, telemetry, usage_readings
from lib.dashboard_pages import backlog, inbox, story
from tests import test_dashboard_inbox as inbox_test
from tests.dashboard_test_support import _snapshot, needs_node, run_harness

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "qa-dashboard-lane.py"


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


def boot(tmp_path: Path, port: int = 0, pack: Path | None = None, **extra: str) -> subprocess.Popen[str]:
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
    for _boot in range(2):
        process = boot(tmp_path)
        try:
            url = ready_url(process)
            port = urlsplit(url).port
            assert port and url == f"http://127.0.0.1:{port}/"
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
            scenarios = [{"id": "qa-1", "result": "verified"}, {"id": "qa-2", "result": "needs-human"}]
            media = [{"kind": "image", "lane": 1, "path_parts": [f"{sid}/shot.png"], "result": result,
                      "scenario": sid} for sid, result in (("qa-1", "verified"), ("qa-2", "needs-human"))]
            assert [(job["action"], job["qa"]) for job in ship["jobs"]] == [("qa", {
                "runner": "cursor-cloud", "state": "reported", "result": "PASS",
                "run": ["0123456789abcdef", "0123456789abcdef"], "evidence": "present", "evidence_label": None,
                "comment": "9000000005", "pr": None, "scenarios": scenarios, "media": media,
            })]
            assert shipped["qa"] == [{
                "repo": "maxharris1/factory", "ticket_id": "5", "runner": "cursor-cloud", "arm": "primary",
                "state": "reported", "scope": "full", "result": "PASS", "lanes": 1, "lane_nos": [1], "passed": 1,
                "total": 2, "elapsed_seconds": 75, "run": ["0123456789abcdef", "0123456789abcdef"], "evidence": "present",
                "evidence_label": None, "comment": "9000000005", "pr": None, "scenarios": scenarios, "media": media,
            }]
            run_url = f"{url}qa/runs/{'0123456789abcdef' * 2}"
            for sid in ("qa-1", "qa-2"):
                with urllib.request.urlopen(f"{run_url}/lane-1/{sid}/shot.png", timeout=5) as response:
                    assert response.status == 200
                    assert response.headers["Content-Type"] == "image/png"
                    assert response.read().startswith(b"\x89PNG\r\n\x1a\n")
            with urllib.request.urlopen(run_url, timeout=5) as response:
                assert response.status == 200
            qa_run = records["maxharris1/factory#5"]["qa"][0]
            assert [(s["id"], s["result"]) for s in qa_run["scenarios"]] == [
                ("qa-1", "verified"), ("qa-2", "needs-human"),
            ]
            assert len(qa_run["media"]) == 2
            with urllib.request.urlopen(url + "tickets.html", timeout=5) as response:
                assert response.status == 200
                tickets_html = response.read().decode()
            assert 'data-card="maxharris1/factory#4"' in tickets_html
            assert 'data-ticket="maxharris1/factory#5"' in tickets_html
            assert all(record["qa"] == [] for key, record in records.items() if key != "maxharris1/factory#5")
            assert stopped["stopped"] is not None
            with urllib.request.urlopen(url + "evals.json", timeout=5) as response:
                assert len(json.load(response)["weeks"]) == 5
            with urllib.request.urlopen(url + "report.html", timeout=5) as response:
                report_html = response.read().decode()
            assert "No weekly report yet." not in report_html
            assert "<b>6 / 1 / 0 / 1 · 12 lanes, 4.3 h, 0.8 h wait</b>" in report_html
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.2", port)) != 0
        finally:
            process.kill()
            process.wait(timeout=10)


def test_the_lane_serves_a_pack_when_asked(tmp_path: Path) -> None:
    pack = ROOT / "tests" / "fixtures" / "dashboard_backlog" / "status.json"
    process = boot(tmp_path, pack=pack)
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
    process = boot(tmp_path, QA_LANE_POLL_SECONDS="1")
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


def test_the_default_boot_holds_a_docker_build_visibly_until_a_host_qualifies(tmp_path: Path) -> None:
    process = boot(tmp_path, QA_LANE_POLL_SECONDS="1")
    try:
        before: list[str] = []
        page = f"{ready_url(process, before=before)}inbox-capability/inbox.html"
        assert f"inbox capability: {page}" in before

        def seen() -> tuple[list[tuple[str, str]], set[str]]:
            with urllib.request.urlopen(page.replace("inbox.html", "status.json"), timeout=5) as response:
                snapshot = json.load(response)
            flags = [(flag["ticket_id"], flag["detail"].rpartition(". ")[2]) for flag in snapshot["driver_inbox"]
                     if flag["reason"] == "capability-unqualified"]
            return flags, {row["ticket_id"] for row in snapshot["running"]}

        urllib.request.urlopen(page, timeout=5).close()
        assert seen() == ([("301", "Missing: docker")], {"302"})
        deadline = time.monotonic() + 10
        while (now := seen())[0] and time.monotonic() < deadline:
            time.sleep(0.2)
        assert now == ([], {"301", "302"})
    finally:
        process.kill()
        process.wait(timeout=10)


def test_the_default_boot_holds_a_linear_ticket_visibly_until_its_branch_is_corrected(tmp_path: Path) -> None:
    process = boot(tmp_path, QA_LANE_POLL_SECONDS="1")
    try:
        before: list[str] = []
        page = f"{ready_url(process, before=before)}inbox-linear-branch/inbox.html"
        assert f"inbox linear branch: {page}" in before

        def seen() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
            with urllib.request.urlopen(page.replace("inbox.html", "status.json"), timeout=5) as response:
                snapshot = json.load(response)
            flags = [(flag["ticket_id"], flag["detail"]) for flag in snapshot["driver_inbox"]
                     if flag["reason"] == "linear-branch-held"]
            return flags, [(job["ticket_id"], job["action"]) for job in snapshot["queued"]]

        urllib.request.urlopen(page, timeout=5).close()
        assert seen() == ([("FAC-311", "FAC-311 gitBranchName 'Max/Team/FAC-311..Fix' contains '..'")], [])
        deadline = time.monotonic() + 10
        while (now := seen())[0] and time.monotonic() < deadline:
            time.sleep(0.2)
        assert now == ([], [("FAC-311", "build")])
    finally:
        process.kill()
        process.wait(timeout=10)


def _chips(html: str) -> list[tuple[str, str]]:
    return [
        (repo, label)
        for repo, label in re.findall(
            r'<button class="in-filter" type="button" data-repo="([^"]*)" aria-pressed="[^"]*">([^<]*)</button>',
            html,
        )
    ]


def test_the_default_boot_serves_the_inbox_repos_sites_on_the_dashboard_origin(tmp_path: Path) -> None:
    process = boot(tmp_path, QA_LANE_POLL_SECONDS="1")
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        static_page = f"{url}inbox-repos/inbox.html"
        empty_page = f"{url}inbox-repos-empty/inbox.html"
        assert f"inbox repos: {static_page}" in before
        assert f"inbox repos empty: {empty_page}" in before

        with urllib.request.urlopen(static_page, timeout=5) as response:
            html = response.read().decode()
        assert _chips(html) == [("acme/app", "acme/app"), ("Other/APP", "Other/APP"), ("maxharris1/coo", "coo")]
        assert "driver-only" not in html

        empty_status = empty_page.replace("inbox.html", "status.json")
        for _load in range(2):
            with urllib.request.urlopen(empty_page, timeout=5) as response:
                empty_html = response.read().decode()
            assert _chips(empty_html) == [("acme/app", "acme/app"), ("Other/APP", "Other/APP"), ("maxharris1/coo", "coo")]
            with urllib.request.urlopen(empty_status, timeout=5) as response:
                loaded = json.load(response)
            assert [opt.repo for opt in inbox.repo_chips(loaded)] == ["acme/app", "Other/APP", "maxharris1/coo"]
            deadline = time.monotonic() + 10
            current = loaded
            while inbox.groups(current, "acme/app") and time.monotonic() < deadline:
                time.sleep(0.2)
                with urllib.request.urlopen(empty_status, timeout=5) as response:
                    current = json.load(response)
            assert inbox.groups(current, "acme/app") == []
            assert [(opt.repo, opt.label) for opt in inbox.repo_chips(current)] == [
                ("Other/APP", "APP"),
                ("maxharris1/coo", "coo"),
            ]
            assert current["generated_at_epoch"] > loaded["generated_at_epoch"]
    finally:
        process.kill()
        process.wait(timeout=10)


def _load_lane():
    spec = importlib.util.spec_from_file_location("qa_dashboard_lane_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_mounted_site_refreshes_snapshot_timestamp_on_inbox_load(tmp_path: Path) -> None:
    process = boot(tmp_path, QA_LANE_POLL_SECONDS="60")
    try:
        url = ready_url(process)
        for prefix in ("/inbox-order", "/inbox-repos", "/inbox-repos-empty", "/inbox-briefs", "/inbox-capability",
                       "/inbox-linear-branch"):
            base = f"{url}{prefix.lstrip('/')}"
            with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
                boot_epoch = json.load(response)["generated_at_epoch"]
            time.sleep(0.05)
            with urllib.request.urlopen(f"{base}/inbox.html", timeout=5) as response:
                html = response.read().decode()
            match = re.search(r'data-generated="([^"]+)"', html)
            assert match is not None, f"missing data-generated in {prefix}/inbox.html"
            html_generated = float(match.group(1))
            with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
                loaded_epoch = json.load(response)["generated_at_epoch"]
            assert loaded_epoch > boot_epoch, f"{prefix} did not refresh on load"
            assert abs(html_generated - loaded_epoch) < 1.0
            if prefix == "/inbox-repos":
                assert _chips(html) == [("acme/app", "acme/app"), ("Other/APP", "Other/APP"), ("maxharris1/coo", "coo")]
            time.sleep(0.05)
            with urllib.request.urlopen(f"{base}/inbox.html", timeout=5) as response:
                response.read()
            with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
                reloaded_epoch = json.load(response)["generated_at_epoch"]
            assert reloaded_epoch > loaded_epoch, f"{prefix} did not refresh on reload"
    finally:
        process.kill()
        process.wait(timeout=10)


def test_mounted_site_load_refreshes_past_stale_window_and_ignores_superseded_poll(
    tmp_path: Path, monkeypatch
) -> None:
    lane = _load_lane()
    clock = [1000.0]
    monkeypatch.setattr(lane.time, "time", lambda: clock[0])

    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    snapshot = {**_snapshot(seed_dir), **json.loads(lane.REPOS_PACK.read_text(encoding="utf-8"))}

    static_dir = tmp_path / "static"
    site = lane.MountedSite(static_dir, snapshot, "/inbox-repos")
    assert json.loads((static_dir / "status.json").read_text(encoding="utf-8"))["generated_at_epoch"] == 1000.0

    clock[0] = 1200.0
    site.load()
    assert json.loads((static_dir / "status.json").read_text(encoding="utf-8"))["generated_at_epoch"] == 1200.0
    assert 'data-generated="1200.0"' in (static_dir / "inbox.html").read_text(encoding="utf-8")
    assert site.timer is None

    polling_dir = tmp_path / "polling"
    polling = lane.MountedSite(polling_dir, snapshot, "/inbox-repos-empty", 60.0, lane.repos_empty_poll)
    stale_timer = None
    try:
        polling.load()
        stale_timer = polling.timer
        assert stale_timer is not None

        clock[0] = 1210.0
        polling.load()
        assert polling.timer is not None and polling.timer is not stale_timer

        clock[0] = 1215.0
        stale_timer.function(*stale_timer.args, **stale_timer.kwargs)

        status = json.loads((polling_dir / "status.json").read_text(encoding="utf-8"))
        assert status["generated_at_epoch"] == 1210.0
        assert inbox.groups(status, "acme/app") != []
    finally:
        if stale_timer is not None:
            stale_timer.cancel()
        if polling.timer is not None:
            polling.timer.cancel()


def test_the_lane_seeds_stale_cursor_weekly_usage_for_the_accounts_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = boot(tmp_path)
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

        connection = http.client.HTTPConnection(urlsplit(url).netloc, timeout=5)
        try:
            connection.request("GET", "/efficiency.html")
            response = connection.getresponse()
            response.read()
            assert (response.status, response.getheader("Location")) == (301, "report.html")
        finally:
            connection.close()

        with urllib.request.urlopen(url + "accounts.html", timeout=5) as response:
            assert response.status == 200
            page = response.read().decode()
        row = re.search(r'<div class="mc-a-row" data-account="cursor-default"[^>]*>.*?<span class="mc-a-devs">', page,
                        flags=re.DOTALL)
        assert row is not None
        assert '<b class="mc-a-left muted">unknown</b>' in row.group(0)
        assert '<span class="mc-a-win">no reading · read 1d 1h ago</span>' in row.group(0)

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


def _kind_and_qa(status: dict, records: dict, addr: str) -> tuple[str, list[dict]]:
    for kind in story.LIVE_KINDS:
        if any(f"{row['repo']}#{row['ticket_id']}" == addr for row in status[kind]):
            return kind, records[addr]["qa"]
    record = records[addr]
    kind = next((flag for flag in story.RECORD_FLAGS if record[flag]), "idle")
    return kind, record["qa"]


def test_the_default_boot_serves_the_ticket_qa_site_for_all_five_kinds_and_hidden_cases(tmp_path: Path) -> None:
    process = boot(tmp_path)
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        base = f"{url}ticket-qa"
        assert f"ticket qa: {base}/ticket.html" in before

        with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
            boot_epoch = json.load(response)["generated_at_epoch"]
        time.sleep(0.05)
        with urllib.request.urlopen(f"{base}/ticket.html", timeout=5) as response:
            assert response.status == 200
        with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
            status = json.load(response)
        with urllib.request.urlopen(f"{base}/tickets.json", timeout=5) as response:
            tickets_doc = json.load(response)
        assert status["generated_at_epoch"] > boot_epoch
        records = tickets_doc["tickets"]

        expected_kinds = {
            "101": ("running", 2),
            "102": ("queued", 1),
            "103": ("idle", 1),
            "104": ("stopped", 1),
            "105": ("shipped", 1),
            "106": ("idle", 0),
            "107": ("idle", 0),
        }
        for tid, (kind, qa_count) in expected_kinds.items():
            addr = f"maxharris1/factory#{tid}"
            got_kind, got_qa = _kind_and_qa(status, records, addr)
            assert got_kind == kind, (tid, got_kind)
            assert len(got_qa) == qa_count, (tid, got_qa)

        shipped = records["maxharris1/factory#105"]
        (ship_visit,) = (visit for visit in shipped["visits"] if visit["state"] == "ship")
        assert [(job["action"], job["qa"]["runner"], job["qa"]["result"]) for job in ship_visit["jobs"]] == [
            ("qa", "cursor-cloud", "PASS"),
        ]

        with urllib.request.urlopen(f"{base}/tickets.html", timeout=5) as response:
            assert response.status == 200
            board_html = response.read().decode()
        assert 'data-card="maxharris1/factory#101"' in board_html
        row_101 = board_html.split('data-row="maxharris1/factory#101"', 1)[1].split("</tr>", 1)[0]
        assert re.search(r'<td class="mc-tk-td-where">.*?<span>review · codex\b', row_101)
        qa_runs = {(run["ticket_id"], run["runner"]): (run["state"], run["result"]) for run in status["qa"]["runs"]}
        assert qa_runs[("101", "claude-cloud")] == ("running", None)
        assert qa_runs[("103", "claude-cloud")] == ("reported", "PASS")
    finally:
        process.kill()
        process.wait(timeout=10)


def test_the_ticket_qa_site_walks_factory_108_through_an_update_and_back_on_charted_hops(tmp_path: Path) -> None:
    (tmp_path / "evals").mkdir()
    snapshot = _load_lane().seed_ticket_qa(tmp_path / "ticket-qa.db", tmp_path / "evals", time.time())
    visits = snapshot["ticket_records"]["maxharris1/factory#108"]["visits"]
    assert [visit["state"] for visit in visits][-3:] == ["waiting-external", "updating", "waiting-external"]
    assert [visit["off_chart"] for visit in visits] == [False] * len(visits)
    assert [visit["reason"] for visit in visits][-2:] == [
        "PR waiting on an approver conflicts with base, update-from-main queued",
        "trivial update, approval carried, back to waiting on an approver"
        " or update fails once, back to the queue state",
    ]


def test_the_default_boot_serves_the_inbox_briefs_site_with_ready_neutral_and_polled_briefs(tmp_path: Path) -> None:
    process = boot(tmp_path, QA_LANE_POLL_SECONDS="2")
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        base = f"{url}inbox-briefs"
        page = f"{base}/inbox.html"
        assert f"inbox briefs: {page}" in before

        for _load in range(2):
            with urllib.request.urlopen(page, timeout=5) as response:
                assert response.status == 200
            with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
                loaded_status = json.load(response)
            with urllib.request.urlopen(f"{base}/inbox.json", timeout=5) as response:
                loaded_inbox = json.load(response)

            rows = {row["record"]: row for row in loaded_status["tickets"]}
            packets = loaded_inbox["tickets"]
            assert set(packets) == {
                "maxharris1/factory#201",
                "maxharris1/factory#202",
                "maxharris1/factory#203",
                "maxharris1/factory#204",
            }

            rec_action = packets["maxharris1/factory#201"]["brief"]
            assert rec_action is not None and rec_action["status"] == "ready"
            assert rec_action["recommended"]["kind"] == "action"
            assert rec_action["recommended"]["id"] == "retry"
            assert rec_action["recommended"]["reason"]
            assert {"retry", "close", "hand_off"} <= set(rec_action["action_context"])
            assert "retry" in rows["maxharris1/factory#201"]["actions"]

            rec_choice = packets["maxharris1/factory#202"]["brief"]
            assert rec_choice is not None and rec_choice["status"] == "ready"
            assert rec_choice["recommended"]["kind"] == "choice"
            assert rec_choice["recommended"]["id"] == "SQLite local"
            assert len(rec_choice["choices"]) == 2
            assert [choice["label"] for choice in rec_choice["choices"]] == ["SQLite local", "Redis cache"]
            assert all(choice["detail"] and choice["reply_text"] for choice in rec_choice["choices"])
            assert [choice["is_default"] for choice in rec_choice["choices"]] == [True, False]
            assert "answer" in rows["maxharris1/factory#202"]["actions"]

            neutral = packets["maxharris1/factory#203"]["brief"]
            assert neutral is not None and neutral["status"] == "ready"
            assert neutral["recommended"] is None
            assert neutral["choices"] == []

            assert packets["maxharris1/factory#204"]["brief"] is None

            deadline = time.monotonic() + 10
            polled_status = loaded_status
            polled_inbox = loaded_inbox
            while polled_inbox["tickets"]["maxharris1/factory#204"]["brief"] is None and time.monotonic() < deadline:
                time.sleep(0.2)
                with urllib.request.urlopen(f"{base}/inbox.json", timeout=5) as response:
                    polled_inbox = json.load(response)
                with urllib.request.urlopen(f"{base}/status.json", timeout=5) as response:
                    polled_status = json.load(response)

            assert polled_status["generated_at_epoch"] > loaded_status["generated_at_epoch"]
            swapped = polled_inbox["tickets"]["maxharris1/factory#204"]["brief"]
            assert swapped is not None and swapped["status"] == "ready"
            assert swapped["recommended"]["kind"] == "choice"
            assert len(swapped["choices"]) == 2
            assert polled_inbox["tickets"]["maxharris1/factory#201"]["brief"]["recommended"] == rec_action["recommended"]
            assert polled_inbox["tickets"]["maxharris1/factory#202"]["brief"]["recommended"] == rec_choice["recommended"]
            assert polled_inbox["tickets"]["maxharris1/factory#203"]["brief"]["recommended"] is None
    finally:
        process.kill()
        process.wait(timeout=10)


def _get(url: str) -> object:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


@needs_node
def test_the_default_boot_seeds_factory_6_with_a_brief_history_drill_down_and_session_drawer_trigger(
        tmp_path: Path) -> None:
    process = boot(tmp_path)
    try:
        url = ready_url(process)
        site = {name: _get(url + name) for name in ("status.json", "inbox.json", "tickets.json")}
        with urllib.request.urlopen(url + "inbox.html", timeout=5) as response:
            assert response.status == 200
        with urllib.request.urlopen(url + "app.js", timeout=5) as response:
            script = response.read().decode()
        with pytest.raises(urllib.error.HTTPError) as read_only:
            urllib.request.urlopen(url + "api/session", timeout=5)
        assert read_only.value.code == 404
    finally:
        process.kill()
        process.wait(timeout=10)
    lane = _load_lane()
    key = "maxharris1/factory#6"
    packet = site["inbox.json"]["tickets"][key]
    assert packet["substance"]["stuck_reason"] == "the build never went green"
    assert packet["wait_key"] == "stuck|stuck||the build never went green"
    assert packet["brief"]["status"] == "ready"
    assert packet["brief"]["tldr"] == lane.STUCK_BRIEF["tldr"]
    latest = packet["history"]["latest_job"]
    assert latest["has_stream"] is True
    (job,) = (job for visit in site["tickets.json"]["tickets"][key]["visits"] for job in visit["jobs"])
    assert (job["action"], job["finished"], job["has_stream"]) == ("build", True, True)
    full = "".join(job["job_parts"])
    assert full.startswith(latest["job_id"]) and len(full) == 32
    status = site["status.json"]
    (row,) = (row for row in status["tickets"] if row["record"] == key)
    assert all("".join(r.get("job_parts") or []) != full for r in status["running"])
    out = run_harness(
        tmp_path / "page", inbox_test.DRILL_HARNESS, script, status, "inbox", ["in-list", "in-card", "in-toast"],
        [["settle", None], ["click", {"attr": {"data-key": inbox.row_key(row)}}], ["settle", None]],
        tickets=json.dumps(site["tickets.json"]),
        evals={"/api/session": {"status": 404, "body": None},
               "inbox.json": {"status": 200, "body": site["inbox.json"]}},
    )
    card, html = out["text"]["in-card"], out["html"]["in-card"]
    assert lane.STUCK_BRIEF["tldr"] in card
    assert '<ul class="in-history" aria-label="History"><li>stuck</li>' in html
    assert '<details class="in-drill"><summary class="in-drill-sum">' in html
    assert f'<a class="in-inspect" href="ticket.html#t=maxharris1%2Ffactory%236&amp;job={full}">Open the run</a>' in html
    assert "data-drawer-job" not in html and "Open the run" in card
    assert [call for call in out["api"] if call.startswith("/api/ask")] == []
    assert out["tickets"] == 1


class _Browser:
    def __init__(self, origin: str):
        self.origin, self.cookies, self.csrf = origin, {}, ""

    def call(self, path: str, payload: dict | None = None, *, address_bar: bool = False) -> tuple[int, bytes]:
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        if not address_bar:
            headers["X-Factory-CSRF"] = self.csrf
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers.update({"Content-Type": "application/json", "Origin": self.origin})
        request = urllib.request.Request(self.origin + path, data=data, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as refused:
            response = refused
        with response:
            for value in response.headers.get_all("Set-Cookie") or []:
                name, _, rest = value.partition("=")
                cookie = rest.split(";", 1)[0]
                if cookie:
                    self.cookies[name] = cookie
                else:
                    self.cookies.pop(name, None)
            return response.status, response.read()

    def json(self, path: str, payload: dict | None = None) -> tuple[int, dict]:
        status, body = self.call(path, payload)
        return status, json.loads(body)

    def sign_in(self, lane) -> None:
        assert self.json("/api/signin", {})[1]["user_code"] == lane.AUTH_USER_CODE
        deadline = time.monotonic() + 15
        while (signed := self.json("/api/signin/poll", {})[1])["state"] == "pending":
            assert time.monotonic() < deadline
            time.sleep(0.5)
        assert signed["login"] == "qa-approver"
        self.csrf = signed["csrf"]


def test_the_inbox_acts_lane_signs_in_as_qa_approver_and_sinks_a_queued_act_locally(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        origin = url.rstrip("/")
        assert f"inbox acts: {origin}{lane.INBOX_ACTS_PREFIX}/" in before
        browser = _Browser(origin)
        status, page = browser.call(f"{lane.INBOX_ACTS_PREFIX}/")
        assert status == 200 and b'href="/inbox.html"' in page
        assert browser.cookies == {lane.LANE_COOKIE: "inbox-acts"}
        assert browser.json("/api/session")[1]["signed_in"] is False
        assert browser.json("/api/signin", {})[1]["user_code"] == lane.AUTH_USER_CODE
        deadline = time.monotonic() + 15
        while (signed := browser.json("/api/signin/poll", {})[1])["state"] == "pending":
            assert time.monotonic() < deadline
            time.sleep(0.5)
        assert signed["login"] == lane.AUTH_LOGIN
        browser.csrf = signed["csrf"]
        session = browser.json("/api/session")[1]
        assert (session["signed_in"], session["login"], session["steer"]) == (True, lane.AUTH_LOGIN, True)
        for ticket, comment_id in (("202", "9202"), ("204", "9204")):
            status, ask = browser.json(f"/api/ask?repo=maxharris1%2Ffactory&id={comment_id}")
            assert status == 200, ask
            assert ask["text"] == lane.INBOX_ACTS_ASKS[comment_id][1]
            assert ask["url"].endswith(f"/maxharris1/factory/issues/{ticket}#issuecomment-{comment_id}")
        assert browser.json("/api/session")[1]["signed_in"] is True

        status, html = browser.call("/inbox.html")
        assert status == 200
        rows = {row["ticket_id"]: row for row in browser.json("/status.json")[1]["tickets"]}
        assert rows.keys() == set(lane.INBOX_BRIEFS_READY) | {"204"}
        listed = set(re.findall(r'data-key="maxharris1/factory#(\d+)"', html.decode()))
        assert listed == rows.keys() - {lane.INBOX_ACTS_PASSED}
        assert rows["201"]["actions"] == ["retry", "close", "hand-off"]
        assert rows["202"]["actions"] == ["answer", "close", "hand-off"]
        assert rows[lane.INBOX_ACTS_PASSED]["owner"]["who"] == "driver"
        packets = browser.json("/inbox.json")[1]["tickets"]
        assert packets["maxharris1/factory#202"]["brief"]["choices"] == lane.INBOX_BRIEFS_READY["202"]["choices"]

        act = {"repo": lane.REPO, "ticket_id": "202", "action": "answer", "expect_state": "waiting-max",
               "expect_why": "question", "expect_comment_id": "9202"}
        assert browser.json("/api/act", act) == (400, {"error": "bad-words"})
        status, posted = browser.json("/api/act", {**act, "words": "Use SQLite in orch.db for wait briefs."})
        assert status == 201
        assert posted["url"].startswith("http://127.0.0.1:")
        assert posted["url"].endswith("/maxharris1/factory/issues/202#issuecomment-9300000001")
    finally:
        process.kill()
        process.wait(timeout=10)
    run = tmp_path / "lane" / "run" / "inbox-acts"
    (comment,) = [json.loads(line) for line in (run / "comments.jsonl").read_text().splitlines()]
    assert (comment["repo"], comment["number"]) == (lane.REPO, 202)
    assert "Use SQLite in orch.db for wait briefs." in comment["body"]
    audit = [json.loads(line) for line in (run / "audit.jsonl").read_text().splitlines()]
    assert [(line["login"], line["ticket_id"], line["result"]) for line in audit] == [
        (lane.AUTH_LOGIN, "202", "bad-words"), (lane.AUTH_LOGIN, "202", "posted")]
    assert list((run / "steer").iterdir()) == []
    assert list((tmp_path / "lane" / "run").glob("**/comments.jsonl")) == [run / "comments.jsonl"]


@needs_node
def test_the_inbox_acts_lane_holds_a_clicked_option_behind_undo_and_advances_the_pick(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        browser = _Browser(ready_url(process).rstrip("/"))
        browser.call(f"{lane.INBOX_ACTS_PREFIX}/")
        snapshot = browser.json("/status.json")[1]
        packets = browser.json("/inbox.json")[1]
        script = browser.call("/app.js")[1].decode()
    finally:
        process.kill()
        process.wait(timeout=10)
    session = {"signed_in": True, "login": lane.AUTH_LOGIN, "csrf": "c", "steer": True}
    snap = ["snap", ["in-list", "in-toast"]]
    out = run_harness(
        tmp_path / "page", inbox_test.INBOX_HARNESS, script, snapshot, "inbox", ["in-list", "in-card", "in-toast"],
        [["settle", None], ["click", {"attr": {"data-key": "maxharris1/factory#201"}}], ["settle", None],
         ["press", ["data-act", "retry"]], ["settle", None], snap, ["button", "Undo"], ["settle", None], snap,
         ["timers", None]],
        evals={"/api/session": {"status": 200, "body": session}, "inbox.json": {"status": 200, "body": packets}},
    )
    held, undone = (step["snap"] for step in out["steps"] if "snap" in step)

    def dim(html: str) -> list[str]:
        return re.findall(r'class="in-row in-dim" data-key="maxharris1/factory#([^"]*)"', html)

    def current(html: str) -> list[str]:
        return re.findall(r'data-key="maxharris1/factory#([^"]*)" tabindex="0" aria-current="true"', html)

    assert dim(held["in-list"]) == ["201"]
    assert current(held["in-list"]) in (["202"], ["204"])
    label = (inbox.OPTION_FOR_WHY.get(("retry", "stuck")) or inbox.OPTIONS["retry"]).label
    assert f"{label} on " in held["in-toast"] and ">Undo</button>" in held["in-toast"]
    assert (dim(undone["in-list"]), current(undone["in-list"])) == ([], ["201"])
    assert ">Undo</button>" not in undone["in-toast"]
    assert out["posts"] == []


def test_the_inbox_acts_fake_github_refuses_unknown_reads_without_ending_the_session() -> None:
    lane = _load_lane()
    github = lane.FakeGitHub(asks=lane.INBOX_ACTS_ASKS)
    threading.Thread(target=github.serve_forever, daemon=True).start()

    def get(path: str, token: str | None) -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            with urllib.request.urlopen(urllib.request.Request(github.base + path, headers=headers), timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as refused:
            with refused:
                return refused.code, json.loads(refused.read())

    try:
        status, comment = get(f"/repos/{lane.REPO}/issues/comments/9202", lane.AUTH_TOKEN)
        assert status == 200 and comment["body"] == lane.INBOX_ACTS_ASKS["9202"][1]
        assert get(f"/repos/{lane.REPO}/issues/comments/9999", lane.AUTH_TOKEN)[0] == 404
        assert get(f"/repos/{lane.REPO}/pulls/201", lane.AUTH_TOKEN)[0] == 404
        assert get(f"/repos/{lane.REPO}/issues/comments/9202", None)[0] == 401
        assert get(f"/repos/{lane.REPO}/issues/comments/9202", "wrong")[0] == 401
    finally:
        github.shutdown()
        github.server_close()


@needs_node
def test_the_inbox_acts_lane_offers_sign_in_on_every_row_card_while_signed_out(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        browser = _Browser(ready_url(process).rstrip("/"))
        browser.call(f"{lane.INBOX_ACTS_PREFIX}/")
        snapshot = browser.json("/status.json")[1]
        packets = browser.json("/inbox.json")[1]
        script = browser.call("/app.js")[1].decode()
    finally:
        process.kill()
        process.wait(timeout=10)
    shown = [ticket for ticket in ("201", "202", "204") if f"maxharris1/factory#{ticket}" in packets["tickets"]]
    assert shown == ["201", "202", "204"]
    steps: list[list] = [["settle", None]]
    for ticket in shown:
        steps += [["click", {"attr": {"data-key": f"maxharris1/factory#{ticket}"}}], ["settle", None],
                  ["snap", ["in-card"]]]
    steps += [["click", {"attr": {"data-key": "maxharris1/factory#201"}}], ["settle", None],
              ["button", "Sign in with GitHub"], ["settle", None], ["snap", ["in-card"]],
              ["timers", None], ["settle", None], ["snap", ["in-card"]]]
    out = run_harness(
        tmp_path / "page", inbox_test.INBOX_HARNESS, script, snapshot, "inbox", ["in-list", "in-card", "in-toast"],
        steps,
        evals={"/api/session": {"status": 200, "body": {"signed_in": False}},
               "inbox.json": {"status": 200, "body": packets},
               "/api/signin": {"status": 200, "body": {"user_code": lane.AUTH_USER_CODE, "interval": 1,
                                                       "verification_uri": "https://github.com/login/device"}},
               "/api/signin/poll": {"status": 200, "body": {"state": "signed-in", "login": lane.AUTH_LOGIN,
                                                            "csrf": "c"}}},
    )
    *cards, code, signed = [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]
    assert len(cards) == len(shown)
    for ticket, card in zip(shown, cards):
        assert f"factory#{ticket}" in card
        assert "Sign in with GitHub to act on this row." in card, ticket
        assert ">Sign in with GitHub</button>" in card, ticket
        assert "data-act=" not in card, ticket
    assert f"<code>{lane.AUTH_USER_CODE}</code>" in code
    assert all(f'data-act="{name}"' in signed for name in ("retry", "close", "hand-off"))
    assert "Sign in with GitHub" not in signed


def _signed_in_drawer(origin: str, lane) -> _Browser:
    browser = _Browser(origin)
    assert browser.call(f"{lane.DRAWER_PREFIX}/")[0] == 200
    browser.sign_in(lane)
    return browser


def _drawer_button(origin: str, lane, action: str) -> str:
    request = urllib.request.Request(f"{origin}{lane.DRAWER_PREFIX}/{action}", data=b"", method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        page = response.read().decode()
    return re.search(r'<output id="drawer-result">(.*?)</output>', page).group(1)


def test_the_session_drawer_fixture_delivers_a_queued_nudge_into_the_live_stream(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        assert "Deliver steer" in page and "Reject steer" in page and "Emit frame" in page
        run = tmp_path / "lane" / "run" / "session-drawer"
        live = json.loads((run / "drawer.json").read_text())["live"]
        status, sent = browser.json(f"/api/jobs/{live}/steer", {"op": "nudge", "text": "Check the cap."})
        assert status in (200, 201, 202), sent
        assert len(list((run / "steer").glob("*.json"))) == 1
        stream = run / "replay" / live / "stream.jsonl"
        seq = len(stream.read_text().splitlines()) + 1

        assert _drawer_button(origin, lane, "deliver") == f"delivered seq {seq}"
        record = json.loads(stream.read_text().splitlines()[-1])
        assert {key: record[key] for key in ("seq", "kind", "actor", "op", "text", "status", "pinned_to_pr")} == {
            "seq": seq, "kind": "steer", "actor": lane.AUTH_LOGIN, "op": "nudge", "text": "Check the cap.",
            "status": "delivered", "pinned_to_pr": False}
        assert list((run / "steer").glob("*.json")) == []
        assert _drawer_button(origin, lane, "deliver") == "no queued steer"
        assert _drawer_button(origin, lane, "reject") == "no queued steer"
        assert len(stream.read_text().splitlines()) == seq
    finally:
        process.kill()
        process.wait(timeout=10)


def _steer_run(lane, tmp_path: Path) -> tuple[Path, dict[str, str]]:
    run = tmp_path / "run"
    jobs = {"live": "job-live", "none": "job-paused"}
    (run / "steer").mkdir(parents=True, mode=0o700)
    (run / "drawer.json").write_text(json.dumps(jobs))
    with sqlite3.connect(run / "orch.db") as connection:
        telemetry.ensure_table(connection)
        lane.insert_telemetry(connection, jobs["live"], "claude", time.time(), run / "replay" / jobs["live"])
        lane.insert_telemetry(connection, jobs["none"], "codex", time.time(), None,
                              attention=lane.DRAWER_PAUSED_ATTENTION)
    return run, jobs


def _queue(lane, run: Path, job: str, op: str, text: str | None = None) -> None:
    lane.steer_control.enqueue_request(run / "steer", lane.steer_control.new_request(job, op, "qa-approver", text=text))


def _paused(run: Path, job: str) -> bool | None:
    with sqlite3.connect(run / "orch.db") as connection:
        (raw,) = connection.execute("SELECT attention FROM job_telemetry WHERE job_id = ?", (job,)).fetchone()
    return None if raw is None else json.loads(raw)["paused"]


def _records(run: Path, job: str) -> list[dict]:
    return [json.loads(line) for line in (run / "replay" / job / "stream.jsonl").read_text().splitlines()]


def test_reject_steer_appends_a_rejected_record_and_empties_the_spool(tmp_path: Path) -> None:
    lane = _load_lane()
    run, jobs = _steer_run(lane, tmp_path)
    _queue(lane, run, jobs["live"], "nudge", "Check the cap.")

    assert lane.settle_steer(run, "rejected") == "rejected seq 1"
    (record,) = _records(run, jobs["live"])
    assert {key: value for key, value in record.items() if key != "ts"} == {
        "seq": 1, "kind": "steer", "actor": "qa-approver", "op": "nudge", "text": "Check the cap.",
        "status": "rejected", "pinned_to_pr": False, "reason": "fixture"}
    assert list((run / "steer").iterdir()) == []
    assert _paused(run, jobs["live"]) is None


def test_settle_steer_takes_the_oldest_request_first(tmp_path: Path) -> None:
    lane = _load_lane()
    run, jobs = _steer_run(lane, tmp_path)
    _queue(lane, run, jobs["live"], "nudge", "first")
    _queue(lane, run, jobs["live"], "nudge", "second")

    assert lane.settle_steer(run, "delivered") == "delivered seq 1"
    assert lane.settle_steer(run, "rejected") == "rejected seq 2"
    assert [(r["text"], r["status"]) for r in _records(run, jobs["live"])] == [
        ("first", "delivered"), ("second", "rejected")]


def test_delivered_pause_and_resume_flip_the_jobs_paused_attention(tmp_path: Path) -> None:
    lane = _load_lane()
    run, jobs = _steer_run(lane, tmp_path)
    _queue(lane, run, jobs["live"], "pause")
    assert lane.settle_steer(run, "delivered") == "delivered seq 1"
    assert _paused(run, jobs["live"]) is True

    _queue(lane, run, jobs["live"], "resume")
    assert lane.settle_steer(run, "delivered") == "delivered seq 2"
    assert _paused(run, jobs["live"]) is False

    _queue(lane, run, jobs["none"], "resume")
    assert lane.settle_steer(run, "delivered") == "delivered seq 1"
    assert _paused(run, jobs["none"]) is False

    _queue(lane, run, jobs["none"], "pause")
    assert lane.settle_steer(run, "rejected") == "rejected seq 2"
    assert _paused(run, jobs["none"]) is False


def test_overlapping_drawer_controls_settle_a_queued_steer_once(tmp_path: Path, monkeypatch) -> None:
    lane = _load_lane()
    spec = importlib.util.spec_from_file_location("factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py")
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    drawer = lane.SessionDrawer(http, tmp_path / "session-drawer", time.time() - 600)
    try:
        parse = lane.steer_control.parse_request
        both_read = threading.Barrier(2)

        def parse_once_both_read(raw):
            try:
                both_read.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                pass
            return parse(raw)

        monkeypatch.setattr(lane.steer_control, "parse_request", parse_once_both_read)
        live = drawer.jobs["live"]
        _queue(lane, drawer.run, live, "nudge", "Only once.")
        start = threading.Barrier(2)
        results: list[str | BaseException] = []

        def deliver() -> None:
            start.wait()
            try:
                results.append(drawer.post(f"{lane.DRAWER_PREFIX}/deliver"))
            except BaseException as error:
                results.append(error)

        threads = [threading.Thread(target=deliver) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        seq = len(_records(drawer.run, live))
        assert sorted(map(str, results)) == sorted([f"delivered seq {seq}", "no queued steer"])
        assert [r["text"] for r in _records(drawer.run, live) if r["kind"] == "steer"].count("Only once.") == 1
    finally:
        drawer.stop()
        drawer.server.server_close()


def test_the_session_drawer_lane_serves_the_held_qa_run_detail(tmp_path: Path) -> None:
    from lib.qa_run_detail import read_qa_run_detail

    lane = _load_lane()
    process = boot(tmp_path)
    try:
        printed: list[str] = []
        origin = ready_url(process, before=printed).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        run_id = re.search(r'<p id="drawer-qa-run">([0-9a-f]{32})</p>', page).group(1)
        assert f"session drawer qa run: {run_id}" in printed
        status, body = browser.call(f"/api/qa/runs/{run_id}", address_bar=True)
        detail = json.loads(body)
        records = browser.json("/tickets.json")[1]["tickets"]
        rows = browser.json("/status.json")[1]["tickets"]
    finally:
        process.kill()
        process.wait(timeout=10)
    assert status == 200, detail
    assert detail["verdict"] == "FAIL"
    assert [scenario["result"] for scenario in detail["scenarios"]] == ["verified", "failed", "verified", "needs-human"]
    assert len(detail["lanes"]) == 2
    assert records["maxharris1/factory#7"]["state"] == "awaiting-ok"
    assert {"ok", "request-changes", "rerun-qa"} <= set(records["maxharris1/factory#7"]["actions"])
    visits = records["maxharris1/factory#7"]["visits"]
    qa_runs_in_visits = ["".join(job["qa"]["run"]) for visit in visits for job in visit["jobs"] if job["action"] == "qa"]
    assert qa_runs_in_visits == [lane.HELD_BLOCKED_RUN, run_id]
    (held,) = (row for row in rows if row["record"] == "maxharris1/factory#7")
    assert held["wait"]["why"] == "visual-qa-review"
    assert {"ok", "request-changes", "rerun-qa"} <= set(held["actions"])

    run = tmp_path / "lane" / "run" / "session-drawer"
    with sqlite3.connect(run / "orch.db") as connection:
        read = read_qa_run_detail(connection, run_id, evidence_root=lane.evidence_root(run))
    assert read["pr_number"] == 7
    assert [entry["criterion"] for entry in read["not_live"]] == ["ac-5"]
    files = [entry for scenario in read["scenarios"] for entry in scenario["files"]]
    assert [entry["path"] for entry in files if entry["exists"] is False] == [lane.HELD_MISSING]
    assert [(entry["path"], entry["mismatch_reason"]) for entry in files if entry["hash_ok"] is False] == [
        (lane.HELD_MISMATCH["path"], lane.HELD_MISMATCH["reason"])]
    by_id = {scenario["id"]: scenario for scenario in read["scenarios"]}
    failed = by_id["qa-2"]
    assert (failed["base_result"], failed["base_kind"], failed["repeats"]) == ("verified", "base-check", 2)
    assert [finding["tag"] for finding in failed["findings"]] == ["[blocking]"]
    assert all(failed["findings"][0][key] for key in ("steps", "expected", "observed")) and failed["observed"]
    assert {entry["path"] for entry in failed["files"]} >= {"qa-2/video.webm", "qa-2/trace.zip"}
    assert by_id["qa-3"]["is_new"] is True
    assert by_id["qa-4"]["observed"]
    head, base = read["lanes"]
    assert (head["kind"], head["has_stream"], head["has_browser"]) == ("head", True, True)
    assert (base["kind"], base["has_stream"]) == ("base-check", False) and base["agent_url"]
    frames = run / "replay" / lane.HELD_LANES["head"] / "browser" / "frames"
    assert len({frame.read_bytes() for frame in frames.glob("*.jpg")}) == 4


def test_the_sign_in_lane_spools_a_qa_ruling_on_the_held_run_and_inbox_acts_does_not(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        run_id = re.search(r'<p id="drawer-qa-run">([0-9a-f]{32})</p>', page).group(1)
        path = f"/api/qa/runs/{run_id}/ruling"
        ruling = {"ruling": "wrong", "reason": "The base check failed too."}
        status, queued = browser.json(path, ruling)

        run = tmp_path / "lane" / "run"
        (written,) = (run / "session-drawer" / "settings").iterdir()
        request = json.loads(written.read_bytes())
        assert (status, queued) == (202, {"queued": True, "id": request["id"]})
        assert {key: request[key] for key in ("target", "run_id", "actor", "ruling", "reason")} == {
            "target": "qa-ruling", "run_id": run_id, "actor": "qa-approver", **ruling,
        }

        inbox_browser = _Browser(origin)
        assert inbox_browser.call(f"{lane.INBOX_ACTS_PREFIX}/")[0] == 200
        inbox_browser.sign_in(lane)
        assert inbox_browser.json(path, ruling) == (404, {"error": "not-found"})
        assert not (run / "inbox-acts" / "settings").exists()
    finally:
        process.kill()
        process.wait(timeout=10)


def test_the_session_drawer_emits_cloud_qa_checkpoints(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        assert "Emit checkpoint" in page
        run_id = re.search(r'<p id="drawer-qa-live">([0-9a-f]{32})</p>', page).group(1)
        detail = browser.json(f"/api/qa/runs/{run_id}")[1]
        assert (detail["ticket_id"], detail["state"]) == ("7", "running")
        (cloud,) = detail["lanes"]
        assert (cloud["lane_no"], cloud["state"], cloud["feed"]) == (1, "running", "checkpoints")
        assert cloud["has_stream"] and cloud["has_browser"] and cloud["agent_url"]
        assert cloud["scenarios"] == ["qa-1", "qa-2", "qa-3", "qa-4"]
        job = "".join(cloud["lane"])
        run = tmp_path / "lane" / "run" / "session-drawer"

        def results():
            return [(r["id"], r["result"]) for r in _records(run, job)
                    if r["kind"] == "scenario" and r["phase"] == "end"]

        initial = [("s-1", "verified"), ("s-2", "failed")]
        assert results() == initial
        shot = next(r for r in _records(run, job) if r.get("action") == "checkpoint" and r["scenario"] == "s-2")
        status, image = browser.call(f"/api/jobs/{job}/browser/frames/{shot['frame_id']}.jpg", address_bar=True)
        assert status == 200 and image.startswith(b"\xff\xd8")
        assert _drawer_button(origin, lane, "checkpoint") == "checkpoint qa-3"
        assert results() == [*initial, ("s-3", "verified")]
        assert _drawer_button(origin, lane, "checkpoint") == "checkpoint qa-4"
        assert _drawer_button(origin, lane, "checkpoint") == "no scenario left"
        assert results() == [*initial, ("s-3", "verified"), ("s-4", "verified")]
    finally:
        process.kill()
        process.wait(timeout=10)


def test_the_session_drawer_qa_twins_match_while_running_and_after_they_finish(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        runs = {name: re.search(rf'<p id="drawer-qa-twin-{name}">([0-9a-f]{{32}})</p>', page).group(1)
                for name in lane.DRAWER_QA_TWINS}
        root = tmp_path / "lane" / "run" / "session-drawer"

        def twins() -> list[dict]:
            details = [browser.json(f"/api/qa/runs/{runs[name]}")[1] for name in ("local", "cloud")]
            rows = []
            for name, detail in zip(("local", "cloud"), details, strict=True):
                (row,) = detail["lanes"]
                assert row["runner"] == lane.DRAWER_QA_TWINS[name]["runner"]
                assert row["agent_url"] == lane.DRAWER_QA_TWINS[name]["agent_url"]
                rows.append({"state": detail["state"], "verdict": detail["verdict"],
                             "results": [s["result"] for s in detail["scenarios"]],
                             **{key: row[key] for key in ("state", "feed", "has_stream", "checkpoint_keys", "scenarios")},
                             "stream": _records(root, lane.DRAWER_QA_TWINS[name]["lane"])})
            return rows

        local, cloud = twins()
        assert local == cloud and (local["state"], local["feed"]) == ("running", "replay")
        live = {"".join(r["lane"]): r["telemetry"] for r in browser.json("/status.json")[1]["qa"]["lanes"] if r["lane"]}
        running = [live[lane.DRAWER_QA_TWINS[name]["lane"]] for name in ("local", "cloud")]
        assert _drawer_button(origin, lane, "emit-qa-twins") == "twins qa-2"
        assert _drawer_button(origin, lane, "emit-qa-twins") == "no scenario left"
        assert _drawer_button(origin, lane, "finish-qa-twins") == "finished qa twins"
        assert _drawer_button(origin, lane, "finish-qa-twins") == "no running qa twins"
        local, cloud = twins()
        deadline = time.monotonic() + 15
        while True:
            recent = {row["job"]: row for row in browser.json("/status.json")[1]["telemetry"]["recent"]}
            ended = [recent.get(lane.DRAWER_QA_TWINS[name]["lane"][:8]) for name in ("local", "cloud")]
            if all(ended) or time.monotonic() > deadline:
                break
            time.sleep(0.2)
    finally:
        process.kill()
        process.wait(timeout=10)
    totals = ("harness", "cost_usd", "tokens_in", "tokens_cached", "tokens_out", "tool_calls", "files_touched", "commands")
    assert [running[0][key] for key in totals] == [running[1][key] for key in totals]
    assert local == cloud and (local["state"], local["feed"]) == ("reported", "replay")
    assert (local["verdict"], local["results"]) == ("PASS", ["verified", "verified"])
    assert all(row and row["finished"] and row["cost_usd"] == 0.57 for row in ended)
    assert [ended[0][key] for key in totals] == [ended[1][key] for key in totals]


def test_the_session_drawer_lane_reports_its_running_qa_run_on_a_button(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        run_id = re.search(r'<p id="drawer-qa-live-run">([0-9a-f]{32})</p>', page).group(1)
        assert "Report QA run" in page
        waiting = json.loads(browser.call(f"/api/qa/runs/{run_id}", address_bar=True)[1])
        reported = _drawer_button(origin, lane, "report-qa")
        graded = json.loads(browser.call(f"/api/qa/runs/{run_id}", address_bar=True)[1])
        again = _drawer_button(origin, lane, "report-qa")
    finally:
        process.kill()
        process.wait(timeout=10)
    assert (waiting["state"], waiting["verdict"]) == ("running", None)
    assert [lane_row["state"] for lane_row in waiting["lanes"]] == ["running"]
    assert [(scenario["id"], scenario["result"]) for scenario in waiting["scenarios"]] == [
        (qa, None) for qa in lane.QA_SCENARIOS]
    assert reported == f"reported {run_id}"
    assert (graded["state"], graded["verdict"]) == ("reported", "PASS")
    assert [scenario["result"] for scenario in graded["scenarios"]] == list(lane.QA_SCENARIOS.values())
    assert again == "no running qa run"


def test_the_sign_in_lane_lists_the_live_drawer_job_as_steerable_on_its_floor_tile(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        status, body = browser.call("/status.json", address_bar=True)
    finally:
        process.kill()
        process.wait(timeout=10)
    assert status == 200
    snapshot = json.loads(body)
    jobs = json.loads((tmp_path / "lane" / "run" / "session-drawer" / "drawer.json").read_text())
    rows = {row["job"]: row for row in snapshot["running"]}
    live, missing, none = (rows[jobs[name][:8]] for name in lane.DRAWER_JOBS)
    assert (live["steerable"], live["steer_reason"]) == (True, "ok")
    assert [(row["steerable"], row["steer_reason"]) for row in (missing, none)] == [(None, None)] * 2
    chips = ("device", "job_state", "stale_cause", "stuck", "overdue", "stoppable", "round")
    assert {key: live[key] for key in chips} == {key: missing[key] for key in chips} == {
        "device": "pc", "job_state": "running", "stale_cause": None, "stuck": False, "overdue": False,
        "stoppable": True, "round": None}
    (pc,) = (device for device in snapshot["slots"]["devices"] if device["name"] == "pc")
    seated = sum(row["action"] != "qa" and row.get("venue") != "cloud" for row in rows.values())
    assert (pc["held"], snapshot["slots"]["held"]) == (seated, {"pc": seated})
    assert snapshot["slots"]["box"] == {"name": "pc", "running": seated, "slot_max": pc["slot_max"]}


def test_the_sign_in_lane_seeds_a_running_thoughts_job_with_each_providers_thought(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        status, body = browser.call("/status.json", address_bar=True)
    finally:
        process.kill()
        process.wait(timeout=10)
    assert status == 200
    run = tmp_path / "lane" / "run" / "session-drawer"
    job = json.loads((run / "drawer.json").read_text())["thoughts"]
    assert f"thoughts: {job}" in re.search(r'<p id="drawer-jobs">(.*?)</p>', page).group(1)
    (row,) = [row for row in json.loads(body)["running"] if row["job"] == job[:8]]
    assert row["telemetry"]["has_stream"] is True
    records = _records(run, job)
    assert [record["kind"] for record in records] == ["thinking"] * 4
    *texts, empty = [record["text"] for record in records]
    assert [text.split()[0] for text in texts] == ["Claude", "Codex", "Cursor"] and empty is None


def test_the_sign_in_lane_seeds_rail_telemetry_for_the_live_none_and_replay_jobs(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        status, body = _signed_in_drawer(origin, lane).call("/status.json", address_bar=True)
    finally:
        process.kill()
        process.wait(timeout=10)
    assert status == 200
    snapshot = json.loads(body)
    jobs = json.loads((tmp_path / "lane" / "run" / "session-drawer" / "drawer.json").read_text())
    rows = {row["job"]: row["telemetry"] for row in snapshot["running"]}
    live, none = rows[jobs["live"][:8]], rows[jobs["none"][:8]]
    (replay,) = (t for t in snapshot["telemetry"]["recent"] if t["job"] == jobs[lane.DRAWER_REPLAY][:8])
    keys = ("test_runs", "tests_passed", "tests_failed", "cost_usd", "tokens_in", "tokens_cached",
            "tokens_known", "tool_calls_total", "files_touched")
    assert {k: live[k] for k in keys} == dict(zip(keys, (2, 48, 1, 0.42, 184000, 152720, True, 29, 4)))
    assert {k: none[k] for k in keys} == dict(zip(keys, (0, None, None, None, 0, 0, False, 0, 0)))
    assert {k: replay[k] for k in keys} == dict(zip(keys, (1, 3, 0, 0.31, 96000, 68160, True, 12, 2)))
    assert replay["finished"] is True
    assert [a["status"] for a in replay["subagents"]] == ["finished"]


def test_the_session_drawer_lane_parks_qa_on_two_tickets_and_waives_only_the_unmoved_head(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        printed: list[str] = []
        origin = ready_url(process, before=printed).rstrip("/")
        browser = _signed_in_drawer(origin, lane)
        page = browser.call(f"{lane.DRAWER_PREFIX}/")[1].decode()
        shown = {t: re.search(rf'<p id="drawer-qa-parked-{t}">([0-9a-f]{{32}})</p>', page).group(1) for t in "89"}
        assert f"parked #8: {shown['8']} parked #9: {shown['9']}" in printed
        rows = {row["ticket_id"]: row for row in browser.json("/status.json")[1]["tickets"]}
        records = browser.json("/tickets.json")[1]["tickets"]
        details = {t: browser.json(f"/api/qa/runs/{shown[t]}")[1] for t in "89"}
        act = {"repo": lane.REPO, "action": "waive-qa", "head": lane.PARKED_HEAD,
               "expect_state": "waiting-max", "expect_why": "qa-parked"}
        waived = browser.json("/api/act", {**act, "ticket_id": "8"})
        assert _drawer_button(origin, lane, "move-head") == f"moved #9 to {lane.PARKED_MOVED_HEAD[:12]}"
        moved = browser.json("/api/act", {**act, "ticket_id": "9"})
    finally:
        process.kill()
        process.wait(timeout=10)
    for ticket in "89":
        assert rows[ticket]["wait"]["why"] == "qa-parked"
        assert "waive-qa" in rows[ticket]["actions"]
        history = {"".join(run["run"]): run for run in records[f"maxharris1/factory#{ticket}"]["qa"]}
        assert history.keys() == {run[0] for run in lane.PARKED_RUNS[ticket]}
        assert "".join(details[ticket]["head_parts"]) == lane.PARKED_HEAD
    assert history[shown["9"]]["result"] == "BLOCKED"
    assert (details["8"]["state"], details["8"]["reason"]) == ("cancelled", "job-failed")
    assert (details["9"]["state"], details["9"]["reason"]) == ("reported", lane.PARKED_BLOCKED)
    assert waived[0] == 201 and waived[1]["url"].endswith("/maxharris1/factory/issues/8#issuecomment-9300000001")
    assert moved == (409, {"error": "head-changed", "head": lane.PARKED_MOVED_HEAD})
    comments = tmp_path / "lane" / "run" / "session-drawer" / "comments.jsonl"
    (comment,) = [json.loads(line) for line in comments.read_text().splitlines()]
    assert (comment["number"], comment["body"].splitlines()[0]) == (8, f"/qa waive {lane.PARKED_HEAD}")


def test_the_sign_in_lane_fake_github_answers_the_held_pr_head(tmp_path: Path) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        browser = _signed_in_drawer(ready_url(process).rstrip("/"), lane)
        answer = browser.json("/api/head", {"repo": lane.REPO, "pr": int(lane.HELD_TICKET)})
    finally:
        process.kill()
        process.wait(timeout=10)
    assert answer == (200, {"head": lane.HELD_HEAD})


def _outcome_rows(html: str) -> tuple[str, dict[str, list[str]]]:
    section = re.search(r'id="mc-rp-outcomes">(.*?)</section>', html, re.S).group(1)
    assessment = re.search(r"Assessment\s*</[^>]+>\s*<[^>]+>([^<]+)<", section).group(1)
    drawn = {}
    for row in re.findall(r'<div class="mc-rp-g6 mc-rp-tr">(.*?)</div>', section):
        cells = [unescape(v) for v in re.findall(r'<(?:b|span) class="mc-rp-v[^"]*">([^<]*)</', row)]
        drawn[cells[0]] = cells[1:]
    return assessment, drawn


def test_the_default_boot_serves_a_report_page_per_outcome_cohort(tmp_path: Path) -> None:
    cost, tokens = "Cost, measured, change per delivery", "Tokens, measured, change per delivery"
    expected = {
        "smaller": ("mixed", {
            cost: ["$3.00", "$4.00", "+$0.50", "measured", "2 of 2"],
            tokens: ["4,000", "6,000", "+500", "measured", "2 of 2"],
            "Tokens, estimated, change per delivery": ["600", "1,200", "0", "estimated", "2 of 2"],
            "Cost, estimated, change per delivery": ["unavailable"] * 4 + ["0 of 2"],
        }),
        "repeated": ("mixed", {cost: ["$6.00", "$4.00", "+$0.50", "measured", "4 of 4"],
                               tokens: ["8,000", "6,000", "+500", "measured", "4 of 4"]}),
        "failed-work": ("regressed", {
            "Verified delivery": ["50%", "100%", "-50 pts", "measured", "4 of 4"],
            cost: ["$4.00", "$4.00", "+$1.00", "measured", "4 of 4"],
            tokens: ["6,000", "6,000", "+1,500", "measured", "4 of 4"],
            "Escalations, change per delivery": ["4.0", "4.0", "+1.0", "measured", "4 of 4"],
        }),
        "zero-deliveries": ("regressed", {
            cost: ["$1.00", "$4.00", "unavailable", "measured", "2 of 2"],
            tokens: ["1,000", "6,000", "unavailable", "measured", "2 of 2"],
            "Escalations, change per delivery": ["0.0", "4.0", "unavailable", "measured", "2 of 2"],
        }),
        "partial-coverage": ("mixed", {cost: ["$1.50", "$4.00", "unavailable", "measured", "3 of 4"],
                                       tokens: ["1,500", "6,000", "unavailable", "measured", "3 of 4"]}),
        "worse-escapes": ("regressed", {"Escaped defects": ["25%", "0%", "+25 pts", "measured", "4 of 4"]}),
        "savings": ("improved", {cost: ["$3.00", "$4.00", "-$0.25", "measured", "4 of 4"],
                                 tokens: ["4,000", "6,000", "-500", "measured", "4 of 4"]}),
    }
    process = boot(tmp_path)
    try:
        before: list[str] = []
        url = ready_url(process, before=before)
        assert f"report outcomes: {url}report-outcomes/<cohort>/report.html for {', '.join(expected)}" in before
        for cohort, (assessment, rows) in expected.items():
            base = f"{url}report-outcomes/{cohort}"
            with urllib.request.urlopen(f"{base}/report.html", timeout=5) as response:
                drawn_assessment, drawn = _outcome_rows(response.read().decode())
            assert drawn_assessment == assessment, cohort
            for label, cells in rows.items():
                assert drawn[label] == cells, (cohort, label)
            with urllib.request.urlopen(f"{base}/evals.json", timeout=5) as response:
                assert json.load(response)["release_scorecard"]["comparison"]["assessment"] == assessment
    finally:
        process.kill()
        process.wait(timeout=10)
