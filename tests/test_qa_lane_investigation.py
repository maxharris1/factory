from __future__ import annotations

import json
import math
import sqlite3
import threading
import urllib.parse
from collections.abc import Callable, Iterator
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
from lib.qa_fixture_db import LaneHandle
from lib.qa_lane_investigation import Declined, Eligible, InvestigationRequest, check_eligibility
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
HEALTH = LaneScenario("qa-1", "ac-1", ("GET /health.",), "It answers 200", "dashboard", ())
QA = QaConfig(
    runners=tuple(QaRunner(name, "qa-x") for name in QA_RUNNERS),
    lane=QaLane(boot="python app.py", base_url="http://127.0.0.1:3000"),
    profile="none",
    fixtures_load="make seed",
)


class _TicketList(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"<ul><li><a href='/t/1'>Ticket 1</a></li><li><a href='/t/2'>Ticket 2</a></li></ul>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TicketList)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _no_op(handle: LaneHandle, env: Any) -> None:
    pass


def _write_result(work_dir: Path, **overrides: object) -> None:
    data = {"run_id": "run-1", "lane": 1, "commit": REV_A, "status": "PASS", "scenarios": [{"id": "qa-1"}]}
    (work_dir / RESULT_NAME).write_text(json.dumps({**data, **overrides}), encoding="utf-8")


@pytest.fixture
def lane(tmp_path: Path, server: str) -> SimpleNamespace:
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
        base_url=server, handle=handle, artifact_dir=artifacts, browser=False, env=env, baseline=baseline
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
        url=server,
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
