import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from scripts.verify_dashboard import SetupError, chrome, find_chrome, lane_env

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS = ["/status.json", "/tickets.json", "/evals.json"]
DRAWER = "/session-drawer/"
JOBS = '<p id="drawer-jobs">live: job-1 missing: job-2</p>'
RUN = '<p id="drawer-qa-run">run-7</p>'
try:
    CHROME = find_chrome(None)
except SetupError:
    CHROME = None
needs_chrome = pytest.mark.skipif(CHROME is None, reason="no Chrome or Chromium found")


def verify(*args, timeout=45, **env):
    result = subprocess.run(
        [sys.executable, "scripts/verify_dashboard.py", *args],
        cwd=ROOT, env={**os.environ, **env}, capture_output=True, text=True, timeout=timeout,
    )
    assert not result.stderr, result.stderr
    return result.returncode, json.loads(result.stdout)


@pytest.fixture
def lane(tmp_path):
    (tmp_path / "run").mkdir()
    with closing(sqlite3.connect(tmp_path / "run/orch.db")) as db:
        db.execute("CREATE TABLE scratch (id)")
    requests = []
    pages = {path: (200, "{}") for path in SNAPSHOTS}
    pages[DRAWER] = (200, JOBS + RUN)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.command, self.path))
            status, body = pages[self.path]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/redirect")
            self.end_headers()
            self.wfile.write(body.encode())

        do_POST = do_GET

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield ["--adopt-url", f"http://127.0.0.1:{server.server_port}", "--lane-dir", tmp_path], pages, requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("path, response, expected", [
    ("/evals.json", (200, "not JSON"), "doctor_failed"),
    ("/tickets.json", (302, "{}"), "doctor_failed"),
    (DRAWER, (200, JOBS + '<p id="drawer-qa-live-run">wrong</p>'), "missing_seeded_run"),
    (DRAWER, (200, RUN), "missing_seeded_run"),
])
def test_broken_fixture(lane, path, response, expected):
    args, pages, requests = lane
    pages[path] = response
    code, report = verify(*args, "--preflight-only")
    assert code == (2 if expected == "doctor_failed" else 3)
    assert report["ok"] is False and report["error_kind"] == expected
    assert report.keys() == {"ok", "error_kind", "stage", "message", "exit_code"}
    assert report["exit_code"] == code and report["stage"] == path
    paths = [*SNAPSHOTS, DRAWER]
    assert requests == [("GET", p) for p in paths[:paths.index(path) + 1]]
    print(json.dumps(report))


def test_doctor_checks_the_scratch_database_before_the_drawer(lane, tmp_path):
    args, _, requests = lane
    (tmp_path / "run/orch.db").write_bytes(b"not a sqlite database")
    code, report = verify(*args, "--preflight-only")
    assert code == 2 and report["ok"] is False
    assert (report["error_kind"], report["stage"]) == ("doctor_failed", "status")
    assert requests == [("GET", path) for path in SNAPSHOTS]


def test_doctor_only_leaves_adopted_lane_running(lane, tmp_path):
    args, _, requests = lane
    code, report = verify(*args[:2], "--doctor-only", QA_LANE_DIR=str(tmp_path))
    assert code == 0 and report["stage"] == "doctor"
    assert requests == [("GET", path) for path in SNAPSHOTS]
    code, report = verify(*args, "--preflight-only")
    assert code == 0 and (report["live_job"], report["qa_run"]) == ("job-1", "run-7")


def test_live_state_and_escaping_database_rejected_before_http(lane, tmp_path):
    args, _, requests = lane
    live = tmp_path / ".local/state/factory"
    alias = tmp_path / "alias"
    alias.symlink_to(live)
    for flag, path in [("--scratch-dir", alias), ("--lane-dir", "/srv/orch/qa"), ("--out-dir", live)]:
        code, report = verify(*args, flag, path, HOME=str(tmp_path))
        assert code == 2 and report["error_kind"] == "live_state_rejected"
    db = tmp_path / "run/orch.db"
    db.unlink()
    db.symlink_to(tmp_path.parent / "outside.db")
    code, report = verify(*args, "--preflight-only")
    assert code == 2 and report["error_kind"] == "live_state_rejected"
    assert not requests and not live.exists()


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8787", "http://127.0.0.1:8787@other", "http://localhost.evil:80",
    "http://192.0.2.1:8787", "http://127.0.0.1:8787/api/act", "http://[::1]:0",
])
def test_only_loopback_http_origins(url, tmp_path):
    code, report = verify("--adopt-url", url, "--lane-dir", tmp_path)
    assert code == 2 and report["error_kind"] == "invalid_url"


def test_live_state_scrubbed_from_child_environment(monkeypatch, tmp_path):
    keys = {"ORCH_DB", "ORCH_STATE_DIR", "ORCH_DASHBOARD_DIR", "ORCH_POLL_LOG", "ORCH_DB_BACKUP", "QA_LANE_PACK"}
    for key in keys:
        monkeypatch.setenv(key, str(tmp_path / "stale"))
    env = lane_env(tmp_path)
    assert not keys.intersection(env)
    assert env["QA_LANE_DIR"] == str(tmp_path) and env["QA_LANE_PORT"] == "0"


@needs_chrome
def test_signed_in_journey_observes_ticket_7_failed_qa_proof(tmp_path):
    evidence = tmp_path / "evidence"
    code, report = verify("--out-dir", evidence, "--timeout", "120", timeout=480,
                          TMPDIR=str(tmp_path), QA_LANE_PACK="missing.json")
    print(json.dumps(report))
    assert code == 0 and report["ok"] is True and report["stage"] == "journey"
    assert report["qa_run"] == "7" * 32
    assert (report["selected_scenario_id"], report["proof_scenario_id"], report["proof_criterion_id"]) == (
        "qa-2", "qa-2", "ac-2")
    assert report["viewport"] == "1440x900" and report["tested_revision"] and report["revision"]
    assert 0 < report["time_to_first_proof_seconds"] < 120
    shot = Path(report["screenshot"])
    assert shot == evidence.resolve() / "after-screenshot.png"
    assert shot.read_bytes()[16:24] == (1440).to_bytes(4, "big") + (900).to_bytes(4, "big")
    assert json.loads(Path(report["browser_events"]).read_text()) == []
    assert not list(tmp_path.glob("verify-dashboard-*"))
    url = urlsplit(report["url"])
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection((url.hostname, url.port), timeout=1)


@needs_chrome
def test_browser_answers_favicon_and_blocks_non_loopback_requests(lane):
    args, pages, requests = lane
    origin = args[1]
    pages["/page"] = (200, "<script>fetch('http://192.0.2.1/x').catch(() => {})</script>")
    with chrome(CHROME, (800, 600), 30) as browser:
        browser.send("Page.navigate", url=f"{origin}/page")
        browser.wait("document.readyState === 'complete'", "page")
        assert browser.evaluate("fetch('/favicon.ico').then(r => r.status)") == 204
        browser.wait("new Promise(done => setTimeout(() => done(true), 200))", "settle")
    assert ("GET", "/page") in requests and ("GET", "/favicon.ico") not in requests
    assert {"kind": "blocked", "url": "http://192.0.2.1/x"} in browser.events
    assert browser.process.poll() is not None


@pytest.mark.parametrize("flag, value, expected", [
    ("--chrome", "missing-chrome", "chrome_missing"),
    ("--viewport", "wide", "invalid_viewport"),
])
def test_browser_options_rejected_before_boot(flag, value, expected, tmp_path):
    code, report = verify(flag, tmp_path / value if flag == "--chrome" else value, TMPDIR=str(tmp_path))
    assert code == 2 and report["error_kind"] == expected
    assert not list(tmp_path.iterdir())


def test_boot_timeout_cleans_up_disposable_scratch(tmp_path):
    code, report = verify("--timeout", "0.001", TMPDIR=str(tmp_path))
    assert code == 2 and report["error_kind"] == "lane_boot_failed"
    assert not list(tmp_path.glob("verify-dashboard-*"))


def test_boot_refuses_to_replace_existing_run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    code, report = verify("--scratch-dir", tmp_path)
    assert code == 2 and report["error_kind"] == "lane_boot_failed"
    assert not list(run.iterdir())
