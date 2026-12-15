from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lib import qa_capabilities as caps
from lib import qa_exploration, qa_fixture_db
from lib.brief.qa import Scenario as LaneScenario
from lib.factory_md import QA_RUNNERS, QaConfig, QaLane, QaRunner
from lib.qa_charter import Capture, Probe
from lib.qa_fixture_db import LaneHandle
from lib.qa_lane_investigation import (
    ArtifactIntegrity,
    Declined,
    Eligible,
    HandoverOutcome,
    Investigated,
    InvestigationRequest,
    check_eligibility,
    drive_selection_rapid_switch,
    evaluate_selection_captures,
    investigate,
    investigate_and_handover,
)
from lib.qa_lane_measure import LaneBinding, LaneProbes, LaneTarget, ScratchOwner, measure
from lib.qa_storage import RESULT_CAP, RESULT_NAME

_IDENTITY = {"run_id": "run-1", "lane": 1, "commit": "abc1234"}
_ALLOWED = frozenset({"list-last-item"})
_RESET_COMMAND = "make seed"


def _observation(probe: str = "list-last-item") -> dict[str, object]:
    return {
        "probe": probe,
        "steps": ["Open the list", "Scroll to the bottom"],
        "observed": "Last item visible",
        "counterevidence": None,
        "artifacts": [],
    }


def _record(**overrides: object) -> dict[str, object]:
    return {
        **_IDENTITY,
        "started_at": "2026-12-14T10:00:00Z",
        "ended_at": "2026-12-14T10:01:00Z",
        "stopped": "charter-done",
        "observations": [_observation()],
        "reset": {"command": _RESET_COMMAND, "exit_code": 0},
        **overrides,
    }


def _parse(data: dict[str, object], *, actions: int = 4) -> qa_exploration.Exploration | qa_exploration.Refused:
    return qa_exploration.parse_record(
        data,
        **_IDENTITY,
        allowed=_ALLOWED,
        actions=actions,
        minutes=2,
        expected_reset=_RESET_COMMAND,
        resolve_artifact=lambda _item: None,
    )


@pytest.mark.parametrize(
    ("remaining_seconds", "minutes", "expected"),
    [
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60, 2, True),
        (float((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60), 2, True),
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 + 1, 2, True),
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 - 1, 2, False),
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 - 0.5, 2, False),
        (math.nan, 2, False),
        (math.inf, 2, False),
        (-math.inf, 2, False),
        (-1, 2, False),
        (-600.0, 2, False),
        (0, 2, False),
        (600, 0, False),
        (600, -1, False),
        (600, -10, False),
        (True, 1, False),
        (False, 1, False),
        (600, True, False),
        (600, False, False),
        (600, 2.0, False),
        ("600", 2, False),
        (None, 2, False),
    ],
)
def test_has_handover_reserve_boundary_and_non_finite_inputs(
    remaining_seconds: object, minutes: object, expected: bool
) -> None:
    assert qa_exploration.has_handover_reserve(remaining_seconds, minutes) is expected


def test_parse_record_keeps_probe_error_and_refuses_crashed() -> None:
    parsed = _parse(_record(stopped="probe-error", observations=[_observation(), _observation("invented-probe")]))
    assert isinstance(parsed, qa_exploration.Exploration)
    assert parsed.stopped == "probe-error"
    assert [obs.probe for obs in parsed.observations] == ["list-last-item"]
    assert parsed.dropped_out_of_charter == 1
    assert "stopped: probe-error" in qa_exploration.render(parsed, lane=1)

    over_budget = _parse(_record(stopped="probe-error", observations=[_observation(), _observation()]), actions=1)
    assert isinstance(over_budget, qa_exploration.Exploration)
    assert over_budget.dropped_over_budget == 1
    assert over_budget.stopped == "action-budget"

    refused = _parse(_record(stopped="crashed"))
    assert refused == qa_exploration.Refused("malformed exploration record")

    offer = qa_exploration.Offer(charters=(), minutes=2, actions=4, reset=_RESET_COMMAND)
    assert "probe-error" not in qa_exploration.brief_section(offer, timeout_minutes=10)


@pytest.mark.parametrize(
    ("reset", "expected", "phrase"),
    [
        ({"command": _RESET_COMMAND, "exit_code": 0}, True, "reset confirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": True}, True, "reset confirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": False}, False, "reset unconfirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": "true"}, False, "reset unconfirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": 1}, False, "reset unconfirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": None}, False, "reset unconfirmed"),
    ],
)
def test_reset_verified_flag_controls_confirmation_and_rendering(
    reset: dict[str, object], expected: bool, phrase: str
) -> None:
    parsed = _parse(_record(reset=reset))
    assert isinstance(parsed, qa_exploration.Exploration)
    assert parsed.reset_confirmed is expected
    assert phrase in qa_exploration.render(parsed, lane=1)


REV_A = "a" * 40
REV_B = "b" * 40
NOW = 1000.0
RESERVE = (2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60
EXPLORE = qa_exploration.config(
    {"minutes": 2, "actions": 4, "fixtures": ["long-list"], "consequences": ["stale-view"]}
)
TICKETS = LaneScenario(
    "qa-1",
    "ac-1",
    ("Open the ticket list.", "Select a ticket and read its detail panel."),
    "The detail panel shows the selected ticket",
    "dashboard",
    (),
)
DETAIL = replace(TICKETS, id="qa-2", steps=("Select a ticket and read its detail panel.",))
HEALTH = LaneScenario("qa-1", "ac-1", ("GET /health.",), "It answers 200", "dashboard", ())
QA = QaConfig(
    runners=tuple(QaRunner(name, "qa-x") for name in QA_RUNNERS),
    lane=QaLane(boot="python app.py", base_url="http://127.0.0.1:3000"),
    profile="none",
    fixtures_load="make seed",
)


class _ListServer(ThreadingHTTPServer):
    handle: LaneHandle
    env: dict[str, str]
    stale = False
    selected = shown = ""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _TicketList)
        self.url = f"http://127.0.0.1:{self.server_address[1]}/"
        self.first_pending = threading.Event()
        self.second_loaded = threading.Event()
        self.views: list[str] = []


class _TicketList(BaseHTTPRequestHandler):
    server: _ListServer

    def do_GET(self) -> None:
        app = self.server
        if self.path in ("/select/1", "/select/2"):
            row = self.path[-1]
            if row == "2" and not app.first_pending.wait(3):
                return self.send_error(408)
            app.selected = row
            if row == "1":
                app.first_pending.set()
                if not app.second_loaded.wait(3):
                    return self.send_error(408)
            if app.stale or row == app.selected:
                app.shown = row
            if row == "2":
                app.second_loaded.set()
            body = b"{}"
        elif self.path in ("/", "/state", "/refresh"):
            with qa_fixture_db.open_readonly(app.handle, env=app.env) as conn:
                tickets = {str(key): title for key, title in conn.execute("SELECT id, title FROM tickets ORDER BY id")}
            if self.path == "/":
                body = json.dumps(list(tickets)).encode()
            else:
                app.views.append(self.path)
                body = json.dumps(dict(selected=app.selected, shown=app.shown, title=tickets[app.shown])).encode()
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[_ListServer]:
    httpd = _ListServer()
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def _no_op(handle: LaneHandle, env: Any) -> None:
    pass


def _write_result(work_dir: Path, **overrides: object) -> None:
    data = {"run_id": "run-1", "lane": 1, "commit": REV_A, "status": "PASS", "scenarios": [{"id": "qa-1"}]}
    (work_dir / RESULT_NAME).write_text(json.dumps({**data, **overrides}), encoding="utf-8")


@pytest.fixture
def lane(tmp_path: Path, server: _ListServer) -> SimpleNamespace:
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home)}
    root = tmp_path / "lane-a"
    db = root / "run" / "orch.db"
    db.parent.mkdir(parents=True)
    sqlite3.connect(db).close()
    handle = qa_fixture_db.claim(root, "run/orch.db", lane="lane-a", run_id="run-1", env=env)
    with sqlite3.connect(handle.db) as conn:
        conn.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, title TEXT)")
        conn.executemany("INSERT INTO tickets (title) VALUES (?)", [("first",), ("second",)])
    conn.close()
    qa_fixture_db.snapshot(handle, env=env)
    baseline = qa_fixture_db.aggregate(handle, env=env)
    server.handle, server.env = handle, env
    artifacts = tmp_path / "artifacts" / "lane-a"
    artifacts.mkdir(parents=True)
    binding = LaneBinding(
        revision=REV_A,
        run_id="run-1",
        lane="lane-a",
        attempt=1,
        runner="local-docker",
        owner=ScratchOwner(pid=1001, started=4200, root=str(root)),
        origin="dispatched",
    )
    target = LaneTarget(
        base_url=server.url, handle=handle, artifact_dir=artifacts, browser=False, env=env, baseline=baseline
    )
    probes = LaneProbes(read_owner=lambda b, _t: b.owner)
    measurement = measure(binding, target, QA, probes=probes)
    assert {item.capability: item.status for item in measurement.measured} == {
        caps.APP_SERVICES: caps.MEASURED,
        caps.BROWSER: caps.INAPPLICABLE,
        caps.ARTIFACTS: caps.MEASURED,
        caps.DATASTORE: caps.MEASURED,
        caps.FIXTURES: caps.MEASURED,
    }
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _write_result(work_dir)
    request = InvestigationRequest(
        lane_no=1,
        kind="head",
        binding=binding,
        measurement=measurement,
        qa=QA,
        exploration=EXPLORE,
        scenarios=(TICKETS,),
        work_dir=work_dir,
        lane_deadline=NOW + RESERVE,
        target=target,
        url=server.url,
    )
    return SimpleNamespace(
        env=env, handle=handle, baseline=baseline, target=target, probes=probes, request=request, work_dir=work_dir
    )


def _assert_untouched(lane: SimpleNamespace) -> None:
    assert qa_fixture_db.aggregate(lane.handle, env=lane.env) == lane.baseline
    assert not (lane.work_dir / "exploration").exists()


def test_eligible_on_a_safe_lane(lane: SimpleNamespace) -> None:
    result = check_eligibility(lane.request, clock=lambda: NOW)

    assert isinstance(result, Eligible)
    assert lane.request.url == lane.target.base_url
    assert result.offer.reset == QA.fixtures_load
    ids = [probe.id for probe in result.probes]
    assert "selection-rapid-switch" in ids
    assert len(ids) == len(set(ids))
    assert set(ids) == qa_exploration.offered_probes(EXPLORE, (TICKETS,), lane="lane-a")
    assert not any(probe.writes for probe in result.probes)

    subpath = check_eligibility(
        replace(lane.request, url=f"{lane.target.base_url}tickets/1?tab=detail"), clock=lambda: NOW
    )
    assert subpath == result
    _assert_untouched(lane)


def test_requested_probes_limit_eligible(lane: SimpleNamespace) -> None:
    full = check_eligibility(lane.request, clock=lambda: NOW)
    assert isinstance(full, Eligible)
    offered_ids = [probe.id for probe in full.probes]
    assert len(offered_ids) >= 2

    single = check_eligibility(replace(lane.request, requested=("selection-rapid-switch",)), clock=lambda: NOW)
    assert isinstance(single, Eligible)
    assert [probe.id for probe in single.probes] == ["selection-rapid-switch"]
    assert not any(probe.writes for probe in single.probes)

    reordered = check_eligibility(
        replace(lane.request, requested=(offered_ids[-1], offered_ids[0], offered_ids[-1])), clock=lambda: NOW
    )
    assert isinstance(reordered, Eligible)
    assert [probe.id for probe in reordered.probes] == [offered_ids[0], offered_ids[-1]]
    _assert_untouched(lane)


def _result(**overrides: object) -> Callable[[SimpleNamespace], InvestigationRequest]:
    def setup(lane: SimpleNamespace) -> InvestigationRequest:
        _write_result(lane.work_dir, **overrides)
        return lane.request

    return setup


def _raw_result(raw: bytes) -> Callable[[SimpleNamespace], InvestigationRequest]:
    def setup(lane: SimpleNamespace) -> InvestigationRequest:
        (lane.work_dir / RESULT_NAME).write_bytes(raw)
        return lane.request

    return setup


def _request(**changes: object) -> Callable[[SimpleNamespace], InvestigationRequest]:
    return lambda lane: replace(lane.request, **changes)


def _target(**changes: object) -> Callable[[SimpleNamespace], InvestigationRequest]:
    return lambda lane: replace(lane.request, target=replace(lane.target, **changes))


def _other_run_handle(lane: SimpleNamespace) -> InvestigationRequest:
    return replace(lane.request, target=replace(lane.target, handle=replace(lane.handle, run_id="run-2")))


def _other_lane_handle(lane: SimpleNamespace) -> InvestigationRequest:
    return replace(lane.request, target=replace(lane.target, handle=replace(lane.handle, lane="lane-b")))


def _other_root_handle(lane: SimpleNamespace) -> InvestigationRequest:
    other_root = lane.handle.root.parent / "lane-other"
    other_db = other_root / "run" / "orch.db"
    other_db.parent.mkdir(parents=True)
    sqlite3.connect(other_db).close()
    other = qa_fixture_db.claim(other_root, "run/orch.db", lane="lane-a", run_id="run-1", env=lane.env)
    return replace(lane.request, target=replace(lane.target, handle=other))


def _check_refused(lane: SimpleNamespace) -> InvestigationRequest:
    lane.handle = qa_fixture_db.claim(lane.handle.root, "run/orch.db", lane="lane-a", run_id="run-2", env=lane.env)
    return lane.request


def _port_mismatch(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    port = 1 if parts.port == 65535 else (parts.port or 80) + 1
    return replace(lane.request, url=f"http://{parts.hostname}:{port}/")


def _forged_port_mismatch(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    port = 1 if parts.port == 65535 else (parts.port or 80) + 1
    unmeasured = f"http://{parts.hostname}:{port}/"
    return replace(lane.request, url=unmeasured, target=replace(lane.target, base_url=unmeasured))


def _forged_host_mismatch(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    unmeasured = f"http://localhost:{parts.port}/"
    return replace(lane.request, url=unmeasured, target=replace(lane.target, base_url=unmeasured))


def _target_port_mismatch(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    port = 1 if parts.port == 65535 else (parts.port or 80) + 1
    return replace(lane.request, target=replace(lane.target, base_url=f"http://{parts.hostname}:{port}/"))


def _unmeasured_app_services(lane: SimpleNamespace) -> InvestigationRequest:
    measurement = measure(lane.request.binding, replace(lane.target, base_url=None), QA, probes=lane.probes)
    assert {item.capability: item.status for item in measurement.measured}[caps.APP_SERVICES] == caps.INAPPLICABLE
    return replace(lane.request, measurement=measurement)


def _missing_measured_origin(lane: SimpleNamespace) -> InvestigationRequest:
    return replace(lane.request, measurement=replace(lane.request.measurement, measured_origin=None))


def _missing_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    next(lane.handle.root.glob(".fixture-baseline-*.db")).unlink()
    return lane.request


def _corrupt_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    next(lane.handle.root.glob(".fixture-baseline-*.db")).write_bytes(b"not sqlite")
    return lane.request


def _empty_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    next(lane.handle.root.glob(".fixture-baseline-*.db")).write_bytes(b"")
    return lane.request


def _corrupt_page_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    snap = next(lane.handle.root.glob(".fixture-baseline-*.db"))
    raw = bytearray(snap.read_bytes())
    assert len(raw) >= 8192
    raw[4096:8192] = b"\xff" * 4096
    snap.write_bytes(bytes(raw))
    return lane.request


def _stale_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("DELETE FROM tickets")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.executemany("INSERT INTO tickets (id, title) VALUES (?, ?)", [(1, "first"), (2, "second")])
        conn.commit()
    return lane.request


def _mutated_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'mutated' WHERE id = 1")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'first' WHERE id = 1")
        conn.commit()
    return lane.request


def _extra_table_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("CREATE TABLE extra (id INTEGER PRIMARY KEY)")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("DROP TABLE extra")
        conn.commit()
    return lane.request


def _empty_schema_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("DROP TABLE tickets")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, title TEXT)")
        conn.executemany("INSERT INTO tickets (id, title) VALUES (?, ?)", [(1, "first"), (2, "second")])
        conn.commit()
    return lane.request


def _missing_observations(lane: SimpleNamespace) -> InvestigationRequest:
    return replace(lane.request, measurement=replace(lane.request.measurement, observations=None))


def _missing_measured_baseline(lane: SimpleNamespace) -> InvestigationRequest:
    return replace(lane.request, measurement=replace(lane.request.measurement, measured_baseline=None))


def _same_count_replacement_baseline(lane: SimpleNamespace) -> InvestigationRequest:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'reseeded' WHERE id = 1")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    reseeded_baseline = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'first' WHERE id = 1")
        conn.commit()
    return replace(lane.request, target=replace(lane.target, baseline=reseeded_baseline))


def _forged_baseline_mismatch(lane: SimpleNamespace) -> InvestigationRequest:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("DELETE FROM tickets")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    forged_baseline = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.executemany("INSERT INTO tickets (id, title) VALUES (?, ?)", [(1, "first"), (2, "second")])
        conn.commit()
    return replace(lane.request, target=replace(lane.target, baseline=forged_baseline))


def _symlinked_baseline_snapshot(lane: SimpleNamespace) -> InvestigationRequest:
    snap = next(lane.handle.root.glob(".fixture-baseline-*.db"))
    moved = lane.handle.root.parent / "moved-baseline.db"
    snap.rename(moved)
    snap.symlink_to(moved)
    return lane.request


def _host_mismatch(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    return replace(lane.request, url=f"http://localhost:{parts.port}/")


def _https_target(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    return replace(lane.request, url=f"https://{parts.hostname}:{parts.port}/")


def _userinfo_target(lane: SimpleNamespace) -> InvestigationRequest:
    parts = urllib.parse.urlsplit(lane.target.base_url)
    return replace(lane.request, url=f"http://user@{parts.hostname}:{parts.port}/")


def _control_char_target(lane: SimpleNamespace) -> InvestigationRequest:
    return replace(lane.request, url=f"{lane.target.base_url}\n")


def _missing_result(lane: SimpleNamespace) -> InvestigationRequest:
    (lane.work_dir / RESULT_NAME).unlink()
    return lane.request


def _symlinked_result(lane: SimpleNamespace) -> InvestigationRequest:
    real = lane.work_dir.parent / "elsewhere.json"
    (lane.work_dir / RESULT_NAME).rename(real)
    (lane.work_dir / RESULT_NAME).symlink_to(real)
    return lane.request


def _directory_result(lane: SimpleNamespace) -> InvestigationRequest:
    (lane.work_dir / RESULT_NAME).unlink()
    (lane.work_dir / RESULT_NAME).mkdir()
    return lane.request


def _stale_revision(lane: SimpleNamespace) -> InvestigationRequest:
    _write_result(lane.work_dir, commit=REV_B)
    return replace(lane.request, binding=replace(lane.request.binding, revision=REV_B))


def _rehearsal(lane: SimpleNamespace) -> InvestigationRequest:
    rehearsal = replace(lane.request.binding, origin="rehearsal")
    return replace(lane.request, measurement=measure(rehearsal, lane.target, QA, probes=lane.probes))


def _reset_left_changes(lane: SimpleNamespace) -> InvestigationRequest:
    probes = replace(lane.probes, restore=_no_op)
    measurement = measure(lane.request.binding, lane.target, QA, probes=probes)
    qa_fixture_db.restore(lane.handle, env=lane.env)
    return replace(lane.request, measurement=measurement)


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        pytest.param(_request(exploration=None), "not requested", id="not-requested"),
        pytest.param(
            _request(exploration=replace(EXPLORE, action="write")),
            "write exploration refused: the lane is read-only",
            id="write-action",
        ),
        pytest.param(_missing_result, "no mandatory result", id="missing-result"),
        pytest.param(_symlinked_result, "no mandatory result", id="symlinked-result"),
        pytest.param(_directory_result, "no mandatory result", id="directory-result"),
        pytest.param(_raw_result(b" " * (RESULT_CAP + 1)), "malformed mandatory result", id="oversized"),
        pytest.param(_raw_result(b"PASS"), "malformed mandatory result", id="not-json"),
        pytest.param(_raw_result(b"[" * 100_000), "malformed mandatory result", id="nested-too-deep"),
        pytest.param(_raw_result(b"[]"), "malformed mandatory result", id="json-list"),
        pytest.param(_result(status="<PASS|ISSUES|BLOCKED>"), "malformed mandatory result", id="placeholder"),
        pytest.param(_result(scenarios=[]), "malformed mandatory result", id="no-scenarios"),
        pytest.param(_result(scenarios=["qa-1"]), "malformed mandatory result", id="scenario-not-object"),
        pytest.param(_result(run_id="run-2"), "mandatory result is for another run or lane", id="other-run"),
        pytest.param(_result(lane=2), "mandatory result is for another run or lane", id="other-lane"),
        pytest.param(_result(lane="1"), "mandatory result is for another run or lane", id="string-lane"),
        pytest.param(_result(lane=True), "mandatory result is for another run or lane", id="bool-lane"),
        pytest.param(_result(commit=REV_B), "mandatory result is for another head", id="other-head"),
        pytest.param(_stale_revision, "stale lane measurement (revision)", id="stale-revision"),
        pytest.param(_rehearsal, "stale lane measurement (origin)", id="rehearsal-origin"),
        pytest.param(
            _reset_left_changes,
            f"{caps.FIXTURES} unavailable: reset left 1 tables changed",
            id="reset-left-changes",
        ),
        pytest.param(
            _request(qa=replace(QA, fixtures_load=None)), "fixture reset is not measured", id="reset-unmeasured"
        ),
        pytest.param(_request(scenarios=(HEALTH,)), "no runnable probe", id="no-runnable-probe"),
        pytest.param(_target(handle=None), "no fixture handle", id="no-handle"),
        pytest.param(_other_run_handle, "fixture handle belongs to another lane or run", id="other-run-handle"),
        pytest.param(_other_lane_handle, "fixture handle belongs to another lane or run", id="other-lane-handle"),
        pytest.param(_other_root_handle, "fixture handle belongs to another lane or run", id="other-root-handle"),
        pytest.param(_target(baseline=None), "no claim-time baseline", id="no-baseline"),
        pytest.param(_check_refused, "fixture isolation refused (FixtureRefused)", id="check-refused"),
        pytest.param(_missing_baseline_snapshot, "no fixture baseline snapshot", id="missing-baseline-snapshot"),
        pytest.param(_corrupt_baseline_snapshot, "no fixture baseline snapshot", id="corrupt-baseline-snapshot"),
        pytest.param(_empty_baseline_snapshot, "no fixture baseline snapshot", id="empty-baseline-snapshot"),
        pytest.param(
            _corrupt_page_baseline_snapshot, "no fixture baseline snapshot", id="corrupt-page-baseline-snapshot"
        ),
        pytest.param(
            _stale_baseline_snapshot,
            "fixture baseline snapshot does not match claim-time baseline",
            id="stale-baseline-snapshot",
        ),
        pytest.param(
            _mutated_baseline_snapshot,
            "fixture baseline snapshot does not match claim-time baseline",
            id="mutated-baseline-snapshot",
        ),
        pytest.param(
            _extra_table_baseline_snapshot,
            "fixture baseline snapshot does not match claim-time baseline",
            id="extra-table-baseline-snapshot",
        ),
        pytest.param(
            _empty_schema_baseline_snapshot,
            "fixture baseline snapshot does not match claim-time baseline",
            id="empty-schema-baseline-snapshot",
        ),
        pytest.param(
            _missing_observations,
            "claim-time baseline does not match the measured baseline",
            id="missing-observations",
        ),
        pytest.param(
            _missing_measured_baseline,
            "no measured baseline",
            id="missing-measured-baseline",
        ),
        pytest.param(
            _same_count_replacement_baseline,
            "claim-time baseline does not match the measured baseline",
            id="same-count-replacement-baseline",
        ),
        pytest.param(
            _forged_baseline_mismatch,
            "claim-time baseline does not match the measured baseline",
            id="forged-baseline-mismatch",
        ),
        pytest.param(
            _symlinked_baseline_snapshot, "fixture isolation refused (FixtureRefused)", id="symlinked-baseline-snapshot"
        ),
        pytest.param(_target(base_url=None), "no measured lane origin", id="no-measured-origin"),
        pytest.param(_unmeasured_app_services, "no measured lane origin", id="unmeasured-app-services"),
        pytest.param(_missing_measured_origin, "no measured lane origin", id="missing-measured-origin"),
        pytest.param(_port_mismatch, "target is not the measured lane origin", id="port-mismatch"),
        pytest.param(_forged_port_mismatch, "target is not the measured lane origin", id="forged-port-mismatch"),
        pytest.param(_forged_host_mismatch, "target is not the measured lane origin", id="forged-host-mismatch"),
        pytest.param(_target_port_mismatch, "target is not the measured lane origin", id="target-port-mismatch"),
        pytest.param(_target(base_url="http://example.com/"), "target is not loopback http", id="target-non-loopback"),
        pytest.param(_host_mismatch, "target is not the measured lane origin", id="host-mismatch"),
        pytest.param(_request(url="http://example.com/"), "target is not loopback http", id="non-loopback"),
        pytest.param(_https_target, "target is not loopback http", id="https-target"),
        pytest.param(_userinfo_target, "target is not loopback http", id="userinfo-target"),
        pytest.param(_control_char_target, "target is not loopback http", id="control-char-target"),
        pytest.param(
            _request(requested=("save-double-submit",)), "write probe refused: save-double-submit", id="write-probe"
        ),
        pytest.param(
            _request(requested=("list-change-while-scrolled",)),
            "write probe refused: list-change-while-scrolled",
            id="list-write-probe",
        ),
        pytest.param(
            _request(requested=("invented-probe",)), "probe outside the charter: invented-probe", id="unknown-probe"
        ),
        pytest.param(
            _request(requested=("list-empty",)), "probe outside the charter: list-empty", id="unoffered-read-probe"
        ),
    ],
)
def test_declines(
    lane: SimpleNamespace, setup: Callable[[SimpleNamespace], InvestigationRequest], reason: str
) -> None:
    request = setup(lane)

    assert check_eligibility(request, clock=lambda: NOW) == Declined(reason)
    _assert_untouched(lane)


@pytest.mark.parametrize(
    ("deadline", "eligible"),
    [
        (NOW + RESERVE, True),
        (NOW + RESERVE + 0.5, True),
        (NOW + RESERVE - 1, False),
        (NOW + RESERVE - 0.001, False),
        (NOW - 1, False),
        (math.nan, False),
        (math.inf, False),
    ],
)
def test_reserve_boundary(lane: SimpleNamespace, deadline: float, eligible: bool) -> None:
    result = check_eligibility(replace(lane.request, lane_deadline=deadline), clock=lambda: NOW)

    if eligible:
        assert isinstance(result, Eligible)
    else:
        assert result == Declined("too little lane time for the budget and Hand-over")
    _assert_untouched(lane)


def test_declines_unmeasured_database_in_same_lane_root(lane: SimpleNamespace) -> None:
    other_db = lane.handle.root / "run" / "other.db"
    sqlite3.connect(other_db).close()
    other = qa_fixture_db.claim(lane.handle.root, "run/other.db", lane="lane-a", run_id="run-1", env=lane.env)
    qa_fixture_db.snapshot(other, env=lane.env)
    request = replace(lane.request, target=replace(lane.target, handle=other))

    assert check_eligibility(request, clock=lambda: NOW) == Declined(
        "fixture handle does not match the measured database"
    )
    assert not (lane.work_dir / "exploration").exists()


def test_in_place_baseline_mutation_declines_until_remeasured(lane: SimpleNamespace) -> None:
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'reseeded' WHERE id = 1")
        conn.commit()
    qa_fixture_db.snapshot(lane.handle, env=lane.env)
    reseeded = qa_fixture_db.aggregate(lane.handle, env=lane.env)
    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'first' WHERE id = 1")
        conn.commit()

    lane.baseline["tickets"] = reseeded["tickets"]
    assert check_eligibility(lane.request, clock=lambda: NOW) == Declined(
        "claim-time baseline does not match the measured baseline"
    )

    with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
        conn.execute("UPDATE tickets SET title = 'reseeded' WHERE id = 1")
        conn.commit()
    fresh = measure(lane.request.binding, lane.target, QA, probes=lane.probes)
    assert isinstance(check_eligibility(replace(lane.request, measurement=fresh), clock=lambda: NOW), Eligible)


def test_request_rejects_invalid_fields(lane: SimpleNamespace) -> None:
    for changes in (
        {"lane_no": 0},
        {"lane_no": True},
        {"work_dir": "work"},
        {"lane_deadline": True},
        {"target": "not-a-target"},
        {"url": 123},
        {"url": None},
        {"requested": ["selection-rapid-switch"]},
        {"requested": "selection-rapid-switch"},
        {"requested": (123,)},
    ):
        with pytest.raises(ValueError):
            replace(lane.request, **changes)


class _HttpSession:
    def __init__(self, url: str, pool: ThreadPoolExecutor) -> None:
        self.url = url
        self.pool = pool
        self.pending: list[Future] = []

    def get(self, path: str) -> Any:
        with urllib.request.urlopen(self.url + path, timeout=5) as response:
            return json.load(response)

    def select(self, row: str) -> None:
        self.pending.append(self.pool.submit(self.get, f"select/{row}"))

    def wait_settled(self, deadline: float) -> None:
        for request in self.pending:
            request.result(timeout=deadline - time.monotonic())

    def refresh(self) -> None:
        self.get("refresh")

    def snapshot(self) -> tuple[str, str]:
        state = self.get("state")
        assert state["title"] == {"1": "first", "2": "second"}[state["shown"]]
        return state["selected"], state["shown"]


@pytest.mark.parametrize("stale", [False, True], ids=["control", "stale"])
def test_selection_probe_control_vs_stale(lane: SimpleNamespace, server: _ListServer, stale: bool) -> None:
    server.stale = stale
    probe_id = "selection-rapid-switch"
    request = replace(lane.request, lane_deadline=time.monotonic() + RESERVE + 10, requested=(probe_id,))
    mandatory = lane.work_dir / RESULT_NAME
    before = mandatory.read_bytes()
    eligible = check_eligibility(request)
    assert isinstance(eligible, Eligible)

    def run(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        with ThreadPoolExecutor(max_workers=2) as pool:
            session = _HttpSession(request.url, pool)
            first, second = session.get("")
            return drive_selection_rapid_switch(session, first, second, exploration_dir=folder, deadline=deadline)

    runners = {probe_id: run, "list-last-item": run, "save-double-submit": lambda *_: pytest.fail("write probe")}
    result = investigate(request, runners)
    assert isinstance(result, Investigated)
    assert result.actions == 1
    record = qa_exploration.read(lane.work_dir, eligible.offer, run_id="run-1", lane=1, commit=REV_A)
    assert result.exploration == record
    assert isinstance(record, qa_exploration.Exploration)
    assert record.stopped == "charter-done"
    assert record.reset_confirmed is True
    assert json.loads((lane.work_dir / qa_exploration.RECORD).read_text())["reset"] == {
        "command": QA.fixtures_load, "exit_code": 0, "verified": True,
    }
    assert result.reset.verified is True
    qa_fixture_db.check_record(result.reset.evidence)
    assert server.views == ["/state", "/refresh", "/state"]
    (obs,) = record.observations
    assert obs.probe == probe_id
    shown = "1" if stale else "2"
    assert obs.observed == f"settled selected=2 shown={shown}\nrefreshed selected=2 shown={shown}"
    mismatch = "previous=1 requested=2 selected=2 shown=1"
    assert obs.counterevidence == (f"{mismatch}\n{mismatch}" if stale else None)
    assert ("Counterevidence:" in qa_exploration.render(record, lane=1)) is stale
    assert obs.artifacts == ("exploration/selection-rapid-switch.json",)
    assert json.loads((lane.work_dir / obs.artifacts[0]).read_text()) == [
        dict(previous="1", requested="2", selected="2", shown=shown)
    ] * 2
    assert mandatory.read_bytes() == before
    assert qa_fixture_db.aggregate(lane.handle, env=lane.env) == lane.baseline


def test_only_the_contradicting_capture_is_counterevidence(tmp_path: Path) -> None:
    captures = (Capture("1", "2", "1", "1"), Capture("1", "2", "2", "2"))
    obs = evaluate_selection_captures(captures, tmp_path)
    assert obs.observed == "settled selected=1 shown=1\nrefreshed selected=2 shown=2"
    assert obs.counterevidence == "previous=1 requested=2 selected=1 shown=1"


def test_no_attempt_when_only_handover_time_remains_after_eligibility(lane: SimpleNamespace) -> None:
    readings = iter([NOW])
    result = investigate(
        lane.request,
        {"list-last-item": lambda *_: pytest.fail("ran after deadline")},
        clock=lambda: next(readings, NOW + RESERVE - qa_exploration.HANDOVER_MARGIN_MINUTES * 60),
    )
    assert isinstance(result, Investigated)
    assert result.actions == 0
    assert result.reset.verified is True
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.stopped == "time-budget"


def _write_artifact(work_dir: Path, rel: str, payload: bytes) -> dict[str, object]:
    target = work_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return {"path": rel, "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}


@pytest.mark.parametrize(
    ("outcome", "stopped"),
    [
        ("success", "charter-done"),
        ("action-budget", "action-budget"),
        ("timeout-error", "time-budget"),
        ("timeout-clock", "time-budget"),
        ("probe-error", "probe-error"),
        ("cleanup-error", "charter-done"),
    ],
)
def test_cleanup_and_verified_reset_across_outcomes(lane: SimpleNamespace, outcome: str, stopped: str) -> None:
    top_entry = _write_artifact(lane.work_dir, "summary.txt", b"lane summary evidence")
    scenario_entry = _write_artifact(lane.work_dir, "qa-1/trace.txt", b"mandatory evidence")
    _write_result(
        lane.work_dir,
        artifacts=[top_entry, scenario_entry],
        scenarios=[{"id": "qa-1", "artifacts": [scenario_entry]}],
    )
    mandatory = lane.work_dir / RESULT_NAME
    expected_digests = {
        RESULT_NAME: hashlib.sha256(mandatory.read_bytes()).hexdigest(),
        "summary.txt": top_entry["sha256"],
        "qa-1/trace.txt": scenario_entry["sha256"],
    }
    events = []
    now = NOW

    def run(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        nonlocal now
        events.append("probe")
        with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
            conn.execute("DELETE FROM tickets WHERE id = 2")
            conn.commit()
        if outcome == "timeout-error":
            raise TimeoutError
        if outcome == "timeout-clock":
            now = deadline
        if outcome == "probe-error":
            raise ValueError
        return qa_exploration.Observation(probe.id, (), "read", None, ())

    def cleanup() -> None:
        events.append("cleanup")
        if outcome == "cleanup-error":
            raise RuntimeError("cleanup failed")

    def restore(handle: LaneHandle, *, env: Any = None) -> None:
        events.append("restore")
        assert handle == lane.handle and env == lane.env
        assert qa_fixture_db.aggregate(handle, env=env)["tickets"].rows == 1
        qa_fixture_db.restore(handle, env=env)

    def readback(handle: LaneHandle, *, env: Any = None) -> bool:
        events.append("readback")
        assert handle == lane.handle and env == lane.env
        with urllib.request.urlopen(lane.request.url, timeout=5) as response:
            return json.load(response) == ["1", "2"]

    def handover() -> str:
        events.append("handover")
        for rel, digest in expected_digests.items():
            assert hashlib.sha256((lane.work_dir / rel).read_bytes()).hexdigest() == digest
        return "handed-over"

    request = lane.request
    runners = {"list-last-item": run}
    if outcome == "action-budget":
        request = replace(request, scenarios=(TICKETS, DETAIL), exploration=replace(EXPLORE, actions=1))
        runners = {"list-refresh-while-scrolled": run, "selection-rapid-switch": run}
    if outcome == "success":
        eligible = check_eligibility(request, clock=lambda: now)
        assert isinstance(eligible, Eligible)
        assert eligible.required == (
            (RESULT_NAME, mandatory.stat().st_size, expected_digests[RESULT_NAME]),
            ("summary.txt", top_entry["size"], top_entry["sha256"]),
            ("qa-1/trace.txt", scenario_entry["size"], scenario_entry["sha256"]),
        )
    handover_outcome = investigate_and_handover(
        request, runners, handover, clock=lambda: now, cleanup=cleanup, restore=restore, readback_check=readback
    )
    assert events == ["probe", "cleanup", "restore", "readback", "handover"]
    assert isinstance(handover_outcome, HandoverOutcome)
    assert handover_outcome.handover_result == "handed-over"
    assert handover_outcome.investigation_error is None
    assert handover_outcome.artifacts == ArtifactIntegrity(intact=True, mismatches=())
    result = handover_outcome.investigation
    assert isinstance(result, Investigated)
    assert result.artifacts == ArtifactIntegrity(intact=True, mismatches=())
    assert result.actions == 1
    assert result.cleanup_ran is True
    assert result.cleanup_error == ("RuntimeError" if outcome == "cleanup-error" else None)
    assert result.reset.attempted and result.reset.verified is True
    assert qa_fixture_db.aggregate(lane.handle, env=lane.env) == lane.baseline
    qa_fixture_db.check_record(result.reset.evidence)
    assert result.reset.evidence == qa_fixture_db.evidence(lane.handle, lane.baseline, lane.baseline)
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.stopped == stopped
    assert result.exploration.reset_confirmed is True
    assert "reset confirmed" in qa_exploration.render(result.exploration, lane=1)
    for rel, digest in expected_digests.items():
        assert hashlib.sha256((lane.work_dir / rel).read_bytes()).hexdigest() == digest


def test_non_callable_restore_declines_without_running(lane: SimpleNamespace) -> None:
    result = investigate(
        lane.request,
        {"list-last-item": lambda *_: pytest.fail("ran probe")},
        clock=lambda: NOW,
        cleanup=lambda: pytest.fail("ran cleanup"),
        restore=None,
    )
    assert result == Declined("no fixture reset runner")
    _assert_untouched(lane)


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        ("restore-raises", "fixture reset failed (RuntimeError)"),
        ("noop-row-drift", "reset left 1 table changed"),
        ("noop-update-drift", "reset left 1 table changed"),
        ("readback-stale-handle", "reset readback failed (FixtureRefused)"),
        ("invalid-evidence", "reset readback failed (FixtureRefused)"),
    ],
)
def test_unconfirmed_reset_reported_honestly(lane: SimpleNamespace, failure: str, detail: str) -> None:
    def restore(handle: LaneHandle, *, env: Any = None) -> None:
        if failure == "restore-raises":
            raise RuntimeError("private details")
        if failure == "readback-stale-handle":
            qa_fixture_db.claim(handle.root, handle.db, lane=handle.lane, run_id="run-2", env=env)

    def run(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
            if failure == "noop-row-drift":
                conn.execute("DELETE FROM tickets")
            elif failure == "noop-update-drift":
                conn.execute("UPDATE tickets SET title = 'changed'")
            elif failure == "invalid-evidence":
                conn.execute('CREATE TABLE "invalid name" (id INTEGER)')
            conn.commit()
        lane.baseline.update(qa_fixture_db.aggregate(lane.handle, env=lane.env))
        return qa_exploration.Observation(probe.id, (), "read", None, ())

    result = investigate(
        lane.request,
        {"list-last-item": run},
        clock=lambda: NOW,
        restore=restore,
        readback_check=lambda *_args, **_kwargs: pytest.fail("DB verification failed"),
    )
    assert isinstance(result, Investigated)
    reset = result.reset
    assert reset.attempted and reset.verified is False
    assert reset.detail == detail
    assert reset.exit_code == (1 if failure == "restore-raises" else 0)
    if failure.startswith("noop-"):
        qa_fixture_db.check_record(reset.evidence)
        tickets = {"before_rows": 2, "after_rows": 0 if failure == "noop-row-drift" else 2, "changed": True}
        assert reset.evidence == {"lane": "lane-a", "run_id": "run-1", "tables": {"tickets": tickets}}
    else:
        assert reset.evidence is None
    assert json.loads((lane.work_dir / qa_exploration.RECORD).read_text())["reset"] == {
        "command": QA.fixtures_load, "exit_code": reset.exit_code, "verified": False,
    }
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.stopped == "charter-done"
    assert result.exploration.reset_confirmed is False
    assert "reset unconfirmed" in qa_exploration.render(result.exploration, lane=1)


@pytest.mark.parametrize("value", [False, 1, "true", None, RuntimeError("private details")])
def test_readback_check_requires_true(lane: SimpleNamespace, value: Any) -> None:
    def readback(handle: LaneHandle, *, env: Any = None) -> bool:
        if isinstance(value, Exception):
            raise value
        return value

    result = investigate(lane.request, {}, clock=lambda: NOW, readback_check=readback)
    assert isinstance(result, Investigated)
    assert result.reset.verified is False and result.reset.exit_code == 0
    assert "readback" in result.reset.detail and "private details" not in result.reset.detail
    assert result.reset.evidence == qa_fixture_db.evidence(lane.handle, lane.baseline, lane.baseline)
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.reset_confirmed is False
    assert "reset unconfirmed" in qa_exploration.render(result.exploration, lane=1)


def test_record_write_failure_keeps_reset_report(lane: SimpleNamespace) -> None:
    (lane.work_dir / qa_exploration.RECORD).mkdir(parents=True)

    def cleanup() -> None:
        with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as conn:
            conn.execute("DELETE FROM tickets")
            conn.commit()
        raise RuntimeError

    result = investigate(lane.request, {}, clock=lambda: NOW, cleanup=cleanup)
    assert isinstance(result, Investigated)
    assert result.exploration == qa_exploration.Refused("cannot write exploration record")
    assert result.reset.verified is True
    assert qa_fixture_db.aggregate(lane.handle, env=lane.env) == lane.baseline
    assert result.cleanup_ran and result.cleanup_error == "RuntimeError"


@pytest.mark.parametrize(
    ("actions", "slack", "elapsed", "stop"),
    [(1, 10, 0, "action-budget"), (4, 10, 120, "time-budget"), (4, 0, 119, "time-budget")],
    ids=["one-attempt", "minutes", "handover-reserve"],
)
def test_action_and_time_budget(lane: SimpleNamespace, actions: int, slack: int, elapsed: int, stop: str) -> None:
    request = replace(
        lane.request,
        scenarios=(TICKETS, DETAIL),
        exploration=replace(EXPLORE, actions=actions),
        lane_deadline=NOW + RESERVE + slack,
    )
    now = NOW
    attempts = []

    def clock() -> float:
        nonlocal now
        reading = now
        if now == NOW:
            now += 1
        return reading

    def run(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        nonlocal now
        attempts.append((probe.id, deadline))
        now += elapsed
        return qa_exploration.Observation(probe.id, (), "read", None, ())

    runners = {"selection-rapid-switch": run, "list-refresh-while-scrolled": run}
    result = investigate(request, runners, clock=clock)
    assert isinstance(result, Investigated)
    assert attempts == [("list-refresh-while-scrolled", NOW + 120 + min(1, slack))]
    assert result.actions == 1
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.stopped == stop
    assert not result.exploration.overrun
    assert len(result.exploration.observations) == 1


def test_late_final_runner_reports_time_budget_and_actual_overrun(lane: SimpleNamespace) -> None:
    now = NOW

    def late(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        nonlocal now
        now = deadline + 1
        return qa_exploration.Observation(probe.id, (), "read", None, ())

    result = investigate(lane.request, {"list-last-item": late}, clock=lambda: now)
    assert isinstance(result, Investigated)
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.stopped == "time-budget"
    assert result.exploration.overrun


@pytest.mark.parametrize(
    "bad",
    [
        "other-probe", "exception", "result.json", "../result.json", "exploration/../result.json",
        "absolute", "exploration/link", "exploration/missing", "exploration/subdir", "exploration/alias/result.json",
    ],
)
def test_out_of_scope_outcome_rejected(lane: SimpleNamespace, bad: str) -> None:
    def run(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        if bad == "exception":
            raise RuntimeError
        if bad == "other-probe":
            return qa_exploration.Observation("list-last-item", (), "read", None, ())
        (folder / "subdir").mkdir()
        (folder / "link").symlink_to(lane.work_dir / RESULT_NAME)
        (folder / "alias").symlink_to(lane.work_dir)
        artifact = str(lane.work_dir / RESULT_NAME) if bad == "absolute" else bad
        return qa_exploration.Observation(probe.id, (), "read", None, (artifact,))

    result = investigate(lane.request, {"selection-rapid-switch": run}, clock=lambda: NOW)
    assert isinstance(result, Investigated)
    assert result.actions == 1
    assert isinstance(result.exploration, qa_exploration.Exploration)
    assert result.exploration.stopped == "probe-error"
    assert result.exploration.observations == ()
    assert json.loads((lane.work_dir / qa_exploration.RECORD).read_text())["observations"] == []


@pytest.mark.parametrize("symlink", [False, True], ids=["missing-result", "symlinked-exploration"])
def test_declined_runs_nothing(lane: SimpleNamespace, symlink: bool) -> None:
    folder = lane.work_dir / "exploration"
    if symlink:
        folder.symlink_to(lane.work_dir)
    else:
        _missing_result(lane)
    runners = {"selection-rapid-switch": lambda *_: pytest.fail("ran despite decline")}
    result = investigate(lane.request, runners, clock=lambda: NOW)
    assert isinstance(result, Declined)
    assert not (folder / "exploration.json").exists()
    if not symlink:
        _assert_untouched(lane)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "symlinked-file",
        "symlinked-parent",
        "hardlinked",
        "directory",
        "size-mismatch",
        "sha-mismatch",
        "escaping",
        "absolute",
        "exploration",
        "listed-result",
        "hardlinked-result",
        "non-list-artifacts",
        "non-list-scenario-artifacts",
        "non-mapping-entry",
        "bool-size",
        "uppercase-sha",
        "conflicting-duplicate",
    ],
)
def test_preflight_refuses_bad_required_artifact(lane: SimpleNamespace, case: str) -> None:
    if case == "hardlinked-result":
        os.link(lane.work_dir / RESULT_NAME, lane.work_dir / "result-alias.json")
    elif case == "non-list-artifacts":
        _write_result(lane.work_dir, artifacts="qa-1/trace.txt")
    elif case == "non-list-scenario-artifacts":
        _write_result(lane.work_dir, scenarios=[{"id": "qa-1", "artifacts": "qa-1/trace.txt"}])
    elif case == "non-mapping-entry":
        _write_result(lane.work_dir, artifacts=["qa-1/trace.txt"])
    elif case == "conflicting-duplicate":
        entry = _write_artifact(lane.work_dir, "qa-1/trace.txt", b"mandatory")
        other = {**entry, "sha256": "0" * 64}
        _write_result(lane.work_dir, artifacts=[entry], scenarios=[{"id": "qa-1", "artifacts": [other]}])
    else:
        entry = _write_artifact(lane.work_dir, "qa-1/trace.txt", b"mandatory")
        artifact = lane.work_dir / "qa-1" / "trace.txt"
        if case == "missing":
            artifact.unlink()
        elif case == "symlinked-file":
            outside = lane.work_dir.parent / "target.txt"
            artifact.rename(outside)
            artifact.symlink_to(outside)
        elif case == "symlinked-parent":
            real_dir = lane.work_dir.parent / "real-qa-1"
            artifact.parent.rename(real_dir)
            artifact.parent.symlink_to(real_dir)
        elif case == "hardlinked":
            os.link(artifact, lane.work_dir / "trace-alias.txt")
        elif case == "directory":
            artifact.unlink()
            artifact.mkdir()
        elif case == "size-mismatch":
            entry["size"] = int(entry["size"]) + 1
        elif case == "bool-size":
            entry["size"] = True
        elif case == "sha-mismatch":
            entry["sha256"] = "0" * 64
        elif case == "uppercase-sha":
            entry["sha256"] = str(entry["sha256"]).upper()
        elif case == "escaping":
            outside = lane.work_dir.parent / "outside.txt"
            outside.write_bytes(b"mandatory")
            entry["path"] = "../outside.txt"
        elif case == "absolute":
            entry["path"] = str(artifact)
        elif case == "exploration":
            entry["path"] = "exploration/note.txt"
        elif case == "listed-result":
            raw = (lane.work_dir / RESULT_NAME).read_bytes()
            entry = {"path": RESULT_NAME, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        _write_result(lane.work_dir, scenarios=[{"id": "qa-1", "artifacts": [entry]}])

    declined = check_eligibility(lane.request, clock=lambda: NOW)
    assert isinstance(declined, Declined)
    if case == "hardlinked-result":
        assert declined == Declined("no mandatory result")
    result = investigate(
        lane.request, {"list-last-item": lambda *_: pytest.fail("ran probe")}, clock=lambda: NOW
    )
    assert result == declined
    _assert_untouched(lane)


@pytest.mark.parametrize(
    ("tamper", "expected"),
    [
        ("result-modified", ("result.json: modified",)),
        ("artifact-modified", ("qa-1/trace.txt: modified",)),
        ("artifact-deleted", ("qa-1/trace.txt: missing",)),
        ("artifact-symlinked", ("qa-1/trace.txt: symlinked",)),
        ("parent-symlinked", ("qa-1/trace.txt: symlinked",)),
        ("result-symlinked", ("result.json: symlinked",)),
        ("artifact-hardlinked", ("qa-1/trace.txt: hardlinked",)),
        ("artifact-dir", ("qa-1/trace.txt: not a file",)),
    ],
)
def test_post_run_tampering_detected(lane: SimpleNamespace, tamper: str, expected: tuple[str, ...]) -> None:
    entry = _write_artifact(lane.work_dir, "qa-1/trace.txt", b"mandatory evidence")
    _write_result(lane.work_dir, scenarios=[{"id": "qa-1", "artifacts": [entry]}])
    artifact = lane.work_dir / "qa-1" / "trace.txt"
    mandatory = lane.work_dir / RESULT_NAME
    handover_calls = []

    def run(probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        if tamper == "result-modified":
            mandatory.write_bytes(mandatory.read_bytes() + b" ")
        elif tamper == "artifact-modified":
            artifact.write_bytes(b"tampered evidence!")
        elif tamper == "artifact-deleted":
            artifact.unlink()
        elif tamper == "artifact-symlinked":
            moved = lane.work_dir.parent / "moved-trace.txt"
            artifact.rename(moved)
            artifact.symlink_to(moved)
        elif tamper == "parent-symlinked":
            moved = lane.work_dir.parent / "moved-qa-1"
            artifact.parent.rename(moved)
            artifact.parent.symlink_to(moved)
        elif tamper == "result-symlinked":
            moved = lane.work_dir.parent / "moved-result.json"
            mandatory.rename(moved)
            mandatory.symlink_to(moved)
        elif tamper == "artifact-hardlinked":
            os.link(artifact, lane.work_dir / "hardlinked-trace.txt")
        elif tamper == "artifact-dir":
            artifact.unlink()
            artifact.mkdir()
        return qa_exploration.Observation(probe.id, (), "read", None, ())

    def handover() -> str:
        handover_calls.append("handover")
        return "done"

    outcome = investigate_and_handover(
        lane.request, {"list-last-item": run}, handover, clock=lambda: NOW
    )
    assert handover_calls == ["handover"]
    assert outcome.handover_result == "done"
    assert outcome.investigation_error is None
    assert isinstance(outcome.investigation, Investigated)
    assert outcome.artifacts == ArtifactIntegrity(intact=False, mismatches=expected)
    assert outcome.investigation.artifacts == outcome.artifacts


def test_handover_guaranteed_on_decline_and_crash(lane: SimpleNamespace) -> None:
    mandatory = lane.work_dir / RESULT_NAME
    before = hashlib.sha256(mandatory.read_bytes()).hexdigest()

    declined_calls = []
    declined_outcome = investigate_and_handover(
        replace(lane.request, exploration=None),
        {"list-last-item": lambda *_: pytest.fail("ran on decline")},
        lambda: (declined_calls.append("handover"), "declined-ok")[1],
        clock=lambda: NOW,
    )
    assert declined_calls == ["handover"]
    assert declined_outcome == HandoverOutcome(
        investigation=Declined("not requested"), handover_result="declined-ok", investigation_error=None
    )
    assert declined_outcome.artifacts is None

    crash_calls = []

    def broken_clock() -> float:
        raise RuntimeError("private details")

    crash_outcome = investigate_and_handover(
        lane.request,
        {"list-last-item": lambda *_: pytest.fail("ran with broken clock")},
        lambda: (crash_calls.append("handover"), "crash-ok")[1],
        clock=broken_clock,
    )
    assert crash_calls == ["handover"]
    assert crash_outcome == HandoverOutcome(
        investigation=None, handover_result="crash-ok", investigation_error="RuntimeError"
    )
    assert crash_outcome.artifacts is None
    assert "private details" not in (crash_outcome.investigation_error or "")
    assert hashlib.sha256(mandatory.read_bytes()).hexdigest() == before

    def interrupt_clock() -> float:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        investigate_and_handover(
            lane.request,
            {},
            lambda: pytest.fail("handover ran after BaseException"),
            clock=interrupt_clock,
        )

    def failing_handover() -> None:
        raise ValueError("handover failed")

    with pytest.raises(ValueError, match="handover failed"):
        investigate_and_handover(lane.request, {}, failing_handover, clock=lambda: NOW)
