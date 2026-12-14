from __future__ import annotations

import hashlib
import json
import select
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import qa_browser_evidence, qa_capabilities as caps, qa_evidence, qa_fixture_db, qa_storage
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.qa_runners.local_docker import write_lane_evidence
from tests.conftest import sandbox_env
from tests.dashboard_test_support import Browser, needs_chrome

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_SCRIPT = REPO_ROOT / "tests" / "fixtures" / "local_parity" / "app.py"
SEEDED_BODY = "seeded-note"
SUBMITTED_BODY = "parity-interaction"
QA_CONFIG = QaConfig(
    runners=(QaRunner("local-docker", "local-parity"),),
    lane=QaLane(boot="python tests/fixtures/local_parity/app.py", base_url="http://127.0.0.1"),
    profile="full-stack",
    fixtures_load="seed notes",
)


@dataclass(frozen=True)
class _BootedLane:
    lane_no: int
    run_id: str
    url: str
    handle: qa_fixture_db.LaneHandle
    env: dict[str, str]


@dataclass(frozen=True)
class _JourneyResult:
    record: list[dict[str, object]]
    browser_report: dict
    baseline: dict[str, qa_fixture_db.TableStat]
    first_pass: dict[str, qa_fixture_db.TableStat]
    restored: dict[str, qa_fixture_db.TableStat]
    replayed: dict[str, qa_fixture_db.TableStat]
    assessment: dict[str, caps.Capability]
    evidence_dir: Path
    result_path: Path
    bundle_path: Path
    commit: str


def _head_sha() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()


def _wait_ready(proc: subprocess.Popen[str], timeout: float = 15.0) -> str:
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([proc.stdout], [], [], min(remaining, 0.25))
        if not ready:
            if proc.poll() is not None:
                break
            continue
        line = proc.stdout.readline()
        if not line:
            break
        if line.startswith("ready: "):
            return line.removeprefix("ready: ").strip()
    stderr = proc.stderr.read() if proc.stderr is not None else ""
    raise RuntimeError(f"parity app never became ready (exit={proc.poll()}): {stderr}")


@contextmanager
def _boot_lane(tmp: Path, lane_no: int, run_id: str) -> Iterator[_BootedLane]:
    root = tmp / f"lane-{run_id}-{lane_no}"
    assert not root.exists()
    home = tmp / f"home-{run_id}-{lane_no}"
    proc: subprocess.Popen[str] | None = None
    try:
        root.mkdir(parents=True)
        home.mkdir(parents=True)
        env = sandbox_env(home)
        handle = qa_fixture_db.claim(root, "fixture.db", lane=str(lane_no), run_id=run_id, env=env)
        with qa_fixture_db.open_readwrite(handle, env=env) as conn:
            conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            conn.execute("INSERT INTO notes (body) VALUES (?)", (SEEDED_BODY,))
            conn.commit()
        qa_fixture_db.snapshot(handle, env=env)
        app_env = {
            **env,
            "QA_LANE_ROOT": str(handle.root),
            "QA_LANE_DB": str(handle.db),
            "QA_LANE": handle.lane,
            "QA_RUN_ID": handle.run_id,
        }
        proc = subprocess.Popen(
            [sys.executable, str(APP_SCRIPT)],
            env=app_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        url = _wait_ready(proc)
    except BaseException:
        if proc is not None:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(root, ignore_errors=True)
        raise
    try:
        yield _BootedLane(lane_no=lane_no, run_id=run_id, url=url, handle=handle, env=env)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


class _CdpContext:
    def __init__(self, chrome: Browser) -> None:
        self._chrome = chrome
        self._listeners: dict[str, list[Callable[[object], None]]] = defaultdict(list)
        self._requests: dict[str, tuple[str, str]] = {}
        self.loaded = False

    def on(self, signal: str, callback: Callable[[object], None]) -> None:
        self._listeners[signal].append(callback)

    def remove_listener(self, signal: str, callback: Callable[[object], None]) -> None:
        self._listeners[signal].remove(callback)

    def _emit(self, signal: str, payload: object) -> None:
        for callback in list(self._listeners[signal]):
            callback(payload)

    def flush(self) -> None:
        for event in self._chrome.drain_events():
            method = event.get("method")
            params = event.get("params") or {}
            if method == "Page.loadEventFired":
                self.loaded = True
            elif method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                self._requests[params["requestId"]] = (
                    req.get("method", "GET"),
                    str(params.get("type", "other")).lower(),
                )
            elif method == "Network.responseReceived":
                req_method, req_type = self._requests.get(
                    params.get("requestId", ""),
                    ("GET", str(params.get("type", "other")).lower()),
                )
                res_type = str(params.get("type", req_type)).lower()
                request = SimpleNamespace(
                    method=req_method,
                    resource_type=res_type,
                    is_navigation_request=lambda t=res_type: t == "document",
                )
                status = (params.get("response") or {}).get("status")
                self._emit("response", SimpleNamespace(request=request, status=status))
            elif method == "Network.loadingFailed":
                req_method, req_type = self._requests.get(
                    params.get("requestId", ""),
                    ("GET", str(params.get("type", "other")).lower()),
                )
                res_type = str(params.get("type", req_type)).lower()
                self._emit("requestfailed", SimpleNamespace(method=req_method, resource_type=res_type))
            elif method == "Runtime.consoleAPICalled":
                self._emit("console", SimpleNamespace(type=params.get("type", "other")))
            elif method == "Runtime.exceptionThrown":
                exc = (params.get("exceptionDetails") or {}).get("exception") or {}
                self._emit("weberror", SimpleNamespace(error=SimpleNamespace(name=exc.get("className") or "Error")))


def _api_get_notes(url: str) -> tuple[int, list[dict[str, object]]]:
    with urllib.request.urlopen(f"{url}api/notes", timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))["notes"]


def _api_submit(lane: _BootedLane, body: str) -> int:
    req = urllib.request.Request(
        f"{lane.url}api/notes",
        data=json.dumps({"body": body}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 201
        return int(json.loads(resp.read().decode("utf-8"))["id"])


def _chrome_submit(chrome: Browser, cdp: _CdpContext, lane: _BootedLane, body: str) -> int:
    cdp.loaded = False
    chrome.call("Page.navigate", url=lane.url)
    deadline = time.monotonic() + 15.0
    while not cdp.loaded:
        assert time.monotonic() < deadline, "page never finished loading"
        chrome.call("Page.getFrameTree")
        cdp.flush()
        if not cdp.loaded:
            time.sleep(0.02)
    note_id = chrome.eval(
        f"""new Promise((resolve) => {{
          const input = document.getElementById("note-body");
          const form = document.getElementById("note-form");
          const out = document.getElementById("note-result");
          input.value = {json.dumps(body)};
          const obs = new MutationObserver(() => {{
            if (out.dataset.noteId) {{ obs.disconnect(); resolve(Number(out.dataset.noteId)); }}
          }});
          obs.observe(out, {{attributes: true, childList: true}});
          form.requestSubmit();
        }})"""
    )
    chrome.eval("0")
    cdp.flush()
    return int(note_id)


def _journey(
    lane: _BootedLane,
    submit: Callable[[_BootedLane, str], int],
    *,
    page: object,
    evidence_dir: Path,
    commit: str,
) -> _JourneyResult:
    probes: list[caps.Probe] = []
    status, seeded_notes = _api_get_notes(lane.url)
    assert status == 200
    assert seeded_notes == [{"id": 1, "body": SEEDED_BODY}]
    probes.append(caps.Probe(caps.APP_SERVICES, True, "fixture app responded 200"))
    probes.append(caps.Probe(caps.FIXTURES, True, "seeded note readable over API"))

    baseline = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    expected = [{"kind": "response", "method": "POST", "resource_type": "fetch", "status": 201}]
    with qa_browser_evidence.capture_action(page, "click", expected=expected) as browser_report:
        note_id = submit(lane, SUBMITTED_BODY)
    if (
        browser_report["instrumentation"]
        and set(browser_report["instrumentation"].values()) == {caps.MEASURED}
        and browser_report["observed"]
    ):
        probes.append(caps.Probe(caps.BROWSER, True, "browser events captured"))

    record = qa_fixture_db.rows(lane.handle, "notes", where={"id": note_id}, env=lane.env)
    assert record == [{"id": note_id, "body": SUBMITTED_BODY}]
    first_pass = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    assert first_pass != baseline

    qa_fixture_db.restore(lane.handle, env=lane.env)
    restored = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    assert restored == baseline

    replay_id = submit(lane, SUBMITTED_BODY)
    assert replay_id == note_id
    replayed = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    assert replayed == first_pass
    probes.append(caps.Probe(caps.DATASTORE, True, "record queried, restored and replayed"))

    fixture_ev = qa_fixture_db.evidence(lane.handle, baseline, first_pass)
    staged_ev = evidence_dir.parent / f".{lane.run_id}-fixture-evidence.json"
    evidence_dir.parent.mkdir(parents=True, exist_ok=True)
    qa_fixture_db.write_evidence(lane.handle, fixture_ev, staged_ev, env=lane.env)
    fixture_bytes = staged_ev.read_bytes()
    staged_ev.unlink()

    result_path, bundle_path = write_lane_evidence(
        evidence_dir,
        run_id=lane.run_id,
        lane_no=lane.lane_no,
        result={
            "run_id": lane.run_id,
            "lane": lane.lane_no,
            "commit": commit,
            "status": "PASS",
            "scenarios": [{"id": "s-1", "criterion": "ac-1", "result": "verified", "cause": None}],
        },
        files={
            "fixture-evidence.json": fixture_bytes,
            "record.json": (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"),
            "browser-report.json": (json.dumps(browser_report, sort_keys=True) + "\n").encode("utf-8"),
        },
    )
    assert qa_evidence.stored(evidence_dir)["mismatches"] == []
    probes.append(caps.Probe(caps.ARTIFACTS, True, str(result_path)))

    assessment = {
        cap.name: cap
        for cap in caps.assess(QA_CONFIG, "local-docker", probes, browser=True)
    }
    return _JourneyResult(
        record=record,
        browser_report=browser_report,
        baseline=baseline,
        first_pass=first_pass,
        restored=restored,
        replayed=replayed,
        assessment=assessment,
        evidence_dir=evidence_dir,
        result_path=result_path,
        bundle_path=bundle_path,
        commit=commit,
    )


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@needs_chrome
def test_clean_boot_journey_in_headless_chrome(tmp_path: Path) -> None:
    chrome = Browser()
    try:
        chrome.call("Emulation.setDeviceMetricsOverride", width=1280, height=720, deviceScaleFactor=1, mobile=False)
        chrome.call("Page.enable")
        chrome.call("Network.enable")
        chrome.call("Runtime.enable")
        chrome.drain_events()
        cdp = _CdpContext(chrome)
        page = SimpleNamespace(context=cdp, viewport_size={"width": 1280, "height": 720})
        with _boot_lane(tmp_path, lane_no=1, run_id="run-chrome-1") as lane:
            result = _journey(
                lane,
                lambda current, body: _chrome_submit(chrome, cdp, current, body),
                page=page,
                evidence_dir=tmp_path / "evidence-chrome",
                commit=_head_sha(),
            )
    finally:
        chrome.close()

    assert result.record == [{"id": 2, "body": SUBMITTED_BODY}]
    observed = result.browser_report["observed"]
    assert any(e.get("kind") == "navigation" and e.get("status") == 200 for e in observed), observed
    assert any(
        e.get("kind") == "response" and e.get("method") == "POST" and e.get("status") == 201
        for e in observed
    ), observed
    assert any(e.get("kind") == "console" and e.get("level") == "log" for e in observed), observed
    assert result.browser_report["instrumentation"] == {
        "response": caps.MEASURED,
        "requestfailed": caps.MEASURED,
        "console": caps.MEASURED,
        "weberror": caps.MEASURED,
    }
    assert result.restored == result.baseline
    assert result.replayed == result.first_pass
    assert len(result.assessment) == 5
    for cap in result.assessment.values():
        assert cap.status == caps.MEASURED, cap
        assert cap.verified


def test_clean_boot_journey_over_the_api(tmp_path: Path) -> None:
    with _boot_lane(tmp_path, lane_no=1, run_id="run-api-1") as lane:
        result = _journey(
            lane,
            _api_submit,
            page=object(),
            evidence_dir=tmp_path / "evidence-api",
            commit=_head_sha(),
        )

    assert result.record == [{"id": 2, "body": SUBMITTED_BODY}]
    assert result.restored == result.baseline
    assert result.replayed == result.first_pass
    assert set(result.browser_report["instrumentation"].values()) == {caps.UNAVAILABLE}
    browser_cap = result.assessment[caps.BROWSER]
    assert browser_cap.status == caps.UNVERIFIED
    assert browser_cap.remedy and "local-docker" in browser_cap.remedy
    for name, cap in result.assessment.items():
        if name != caps.BROWSER:
            assert cap.status == caps.MEASURED, cap


def test_saved_artifacts_name_the_exact_run(tmp_path: Path) -> None:
    commit = _head_sha()
    ev1 = tmp_path / "evidence-run-1"
    with _boot_lane(tmp_path, lane_no=1, run_id="run-exact-1") as lane:
        res1 = _journey(lane, _api_submit, page=object(), evidence_dir=ev1, commit=commit)

    result_data = json.loads(res1.result_path.read_text(encoding="utf-8"))
    manifest_data = json.loads((ev1 / qa_evidence.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert result_data["run_id"] == manifest_data["run_id"] == "run-exact-1"
    assert result_data["lane"] == manifest_data["lane"] == 1
    assert result_data["commit"] == manifest_data["commit"] == commit
    assert result_data["artifacts"] == manifest_data["files"]

    with tarfile.open(res1.bundle_path, "r:gz") as tar:
        bundled: dict[str, bytes] = {}
        for member in tar.getmembers():
            if member.isfile():
                extracted = tar.extractfile(member)
                assert extracted is not None
                bundled[member.name] = extracted.read()
    assert set(bundled) == {entry["path"] for entry in result_data["artifacts"]}
    for entry in result_data["artifacts"]:
        payload = bundled[entry["path"]]
        assert len(payload) == entry["size"]
        assert hashlib.sha256(payload).hexdigest() == entry["sha256"]
    fixture_ev = json.loads(bundled["fixture-evidence.json"].decode("utf-8"))
    assert fixture_ev["run_id"] == "run-exact-1"
    assert fixture_ev["lane"] == "1"

    before_second = _snapshot_tree(ev1)

    ev2 = tmp_path / "evidence-run-2"
    with _boot_lane(tmp_path, lane_no=1, run_id="run-exact-2") as lane2:
        res2 = _journey(lane2, _api_submit, page=object(), evidence_dir=ev2, commit=commit)

    result_data_2 = json.loads(res2.result_path.read_text(encoding="utf-8"))
    manifest_data_2 = json.loads((ev2 / qa_evidence.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert result_data_2["run_id"] == manifest_data_2["run_id"] == "run-exact-2"
    assert result_data_2["commit"] == manifest_data_2["commit"] == commit
    with tarfile.open(res2.bundle_path, "r:gz") as tar:
        extracted_2 = tar.extractfile("fixture-evidence.json")
        assert extracted_2 is not None
        fixture_ev_2 = json.loads(extracted_2.read().decode("utf-8"))
    assert fixture_ev_2["run_id"] == "run-exact-2"
    assert fixture_ev_2["lane"] == "1"

    assert _snapshot_tree(ev1) == before_second


def test_write_lane_evidence_refuses_a_result_for_another_run(tmp_path: Path) -> None:
    commit = _head_sha()
    bad_cases = [
        ("mismatched-run-id", {"run_id": "other-run", "lane": 1, "commit": commit}),
        ("mismatched-lane", {"run_id": "run-1", "lane": 2, "commit": commit}),
        ("bool-lane", {"run_id": "run-1", "lane": True, "commit": commit}),
        ("missing-commit", {"run_id": "run-1", "lane": 1}),
        ("short-commit", {"run_id": "run-1", "lane": 1, "commit": commit[:12]}),
        ("upper-commit", {"run_id": "run-1", "lane": 1, "commit": commit.upper()}),
    ]
    for name, bad_result in bad_cases:
        evidence_dir = tmp_path / name
        with pytest.raises(ValueError):
            write_lane_evidence(
                evidence_dir,
                run_id="run-1",
                lane_no=1,
                result=bad_result,
                files={"note.json": b"{}\n"},
            )
        assert not (evidence_dir / qa_storage.RESULT_NAME).exists(), name
        assert not evidence_dir.exists(), name

    accepted_dir = tmp_path / "accepted"
    result_path, bundle_path = write_lane_evidence(
        accepted_dir,
        run_id="run-1",
        lane_no=1,
        result={"run_id": "run-1", "lane": 1, "commit": commit, "status": "PASS"},
        files={"note.json": b"{}\n"},
    )
    assert result_path.is_file()
    assert bundle_path.is_file()

    filled_dir = tmp_path / "filled"
    filled_result, _ = write_lane_evidence(
        filled_dir,
        run_id="run-1",
        lane_no=1,
        result={"commit": commit, "status": "PASS"},
        files={"note.json": b"{}\n"},
    )
    saved = json.loads(filled_result.read_text(encoding="utf-8"))
    assert saved["run_id"] == "run-1"
    assert saved["lane"] == 1
    assert saved["commit"] == commit
