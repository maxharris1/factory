from __future__ import annotations

import json
import sqlite3

import pytest

from lib.qa_lane_progress import Attempt, Milestone, ProviderState
from lib.qa_stage_watch import classify, load_watch_inputs
from tests.test_qa_stage_watch import (
    CUTOFF,
    PROJECT,
    READS,
    STALE_AFTER,
    T0,
    WATCH_POLICY,
    lane,
    verdicts,
    write_attempt,
    write_export,
)

M = Milestone
CHECKOUT = [(0, M.RUNNER_ACCEPTED), (220, M.CHECKOUT_DONE)]
OVERDUE = ("CHECKOUT_DONE", 380.0, "overdue", "observed-wait-over-budget")


def row(lane_id="lane-a", *, state="running", finished=None, launch=None, **kwargs):
    entry = {**lane(lane_id, **kwargs), "state": state}
    if finished is not None:
        entry["finished_at"] = T0 + finished
    if launch is not None:
        entry["launch_called_at"] = T0 + launch
    return entry


def write_db(path, lanes):
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE qa_runs (run_id TEXT, repo TEXT, ticket_id INTEGER, head TEXT);"
        "CREATE TABLE qa_lanes (lane_id TEXT, run_id TEXT, kind TEXT, slice TEXT, runner TEXT, attempt INTEGER,"
        " started_at REAL, finished_at REAL, state TEXT, reason TEXT, launch_called_at REAL);"
    )
    for run_id, repo in {(entry["run_id"], entry["repo"]) for entry in lanes}:
        conn.execute("INSERT INTO qa_runs VALUES (?, ?, 7, 'abc')", (run_id, repo))
    for entry in lanes:
        conn.execute(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?)",
            (entry["lane_id"], entry["run_id"], entry["kind"], entry["runner"], entry["attempt"],
             entry["started_at"], entry.get("finished_at"), entry["state"], entry.get("launch_called_at")),
        )
    conn.commit()
    conn.close()
    return path


def watch(tmp_path, lanes, source):
    if source == "export":
        kwargs = {"observations": write_export(tmp_path / "lanes.jsonl", lanes)}
    else:
        kwargs = {"db": write_db(tmp_path / f"snapshot-{len(list(tmp_path.glob('*.db')))}.db", lanes)}
    inputs = load_watch_inputs(project=PROJECT, progress=tmp_path / "progress", cutoff=CUTOFF, snapshot_at=CUTOFF,
                               policy=WATCH_POLICY, **kwargs)
    return classify(inputs, stale_after=STALE_AFTER)


def stage(result):
    return [(boundary, age, status, reason) for _, _, boundary, age, status, reason in verdicts(result)]


def both(tmp_path, lanes):
    export, snapshot = watch(tmp_path, lanes, "export"), watch(tmp_path, lanes, "db")
    assert export.report() == snapshot.report()
    return export


def checkout(lane_id="lane-a", *, attempt=1, runner="claude-cloud"):
    return Attempt(lane_id, "run-1", attempt, runner)


TERMINAL = [
    ("cancelled", 600), ("timed-out", 600), ("reported", 600), ("dropped", 600), ("gap", 600),
    ("reported", 400), ("cancelled", 220),
]


@pytest.mark.parametrize(("state", "finished"), TERMINAL, ids=[f"{s}@{f}" for s, f in TERMINAL])
def test_terminal_lane_preempts_overdue(tmp_path, state, finished):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)

    active = both(tmp_path, [row()])
    ended = both(tmp_path, [row(state=state, finished=finished)])

    assert stage(active) == [OVERDUE]
    assert stage(ended) == [("CHECKOUT_DONE", None, "ended", f"lane-{state}")]
    assert ended.report()["counts"]["overdue"] == 0


def test_progress_end_keeps_its_own_reason(tmp_path):
    write_attempt(tmp_path / "progress", checkout(), [*CHECKOUT, (500, M.BUNDLE)], reads=READS)
    write_attempt(tmp_path / "progress", checkout("lane-b"), CHECKOUT, reads=READS,
                  provider=ProviderState("finished", T0 + 550))

    result = both(tmp_path, [row(state="reported", finished=560), row("lane-b", state="reported", finished=560,
                                                                      started=1)])

    assert stage(result) == [("BUNDLE", None, "handed-over", "bundled"),
                             ("CHECKOUT_DONE", None, "ended", "provider-finished")]


UNSAFE = [
    ("finish after cutoff", [row(state="cancelled", finished=601)], "finish-after-snapshot"),
    ("launch after cutoff", [row(launch=601)], "launch-after-snapshot"),
    ("later start hidden by earlier duplicate", [row(), row(started=601)], "lane-after-snapshot"),
    ("unknown state", [row(state="paused")], "lane-state-unknown"),
    ("missing state", [row(state=None)], "lane-state-unknown"),
    ("terminal without finish", [row(state="cancelled")], "lane-lifecycle-inconsistent"),
    ("active with finish", [row(finished=500)], "lane-lifecycle-inconsistent"),
    ("finish before start", [row(state="reported", finished=100, started=200)], "lane-lifecycle-inconsistent"),
    ("finish before launch", [row(state="reported", finished=100, launch=150)], "lane-lifecycle-inconsistent"),
    ("two terminal outcomes", [row(state="reported", finished=500), row(state="cancelled", finished=500)],
     "lane-lifecycle-inconsistent"),
    ("two finish times", [row(state="reported", finished=500), row(state="reported", finished=510)],
     "lane-lifecycle-inconsistent"),
    ("start after finish", [row(state="reported", finished=300), row(started=400)], "lane-lifecycle-inconsistent"),
]


@pytest.mark.parametrize(("lanes", "reason"), [case[1:] for case in UNSAFE], ids=[case[0] for case in UNSAFE])
def test_unsafe_lifecycle_cannot_warn(tmp_path, lanes, reason):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)

    result = both(tmp_path, lanes)

    assert verdicts(result) == [(1, "claude-cloud", None, None, "incompatible-input", reason)]
    assert result.report()["counts"]["overdue"] == 0


def test_future_observation_cannot_warn_even_when_terminal(tmp_path):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=[*READS, 601])

    for lanes in ([row()], [row(state="reported", finished=500)]):
        assert verdicts(both(tmp_path, lanes)) == [
            (1, "claude-cloud", None, None, "incompatible-input", "record-after-snapshot"),
        ]


FUTURE_AT = [
    ("single", [{**row(), "at": T0 + 601}]),
    ("duplicate", [{**row(), "at": T0 + 100}, {**row(), "at": T0 + 601}]),
    ("terminal", [{**row(state="cancelled", finished=500), "at": T0 + 601}]),
]


@pytest.mark.parametrize("lanes", [case[1] for case in FUTURE_AT], ids=[case[0] for case in FUTURE_AT])
def test_future_lane_observation_cannot_warn(tmp_path, lanes):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)

    assert verdicts(watch(tmp_path, lanes, "export")) == [
        (1, "claude-cloud", None, None, "incompatible-input", "lane-observed-after-snapshot"),
    ]


def test_lane_observation_at_snapshot_still_counts(tmp_path):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)

    assert stage(watch(tmp_path, [{**row(), "at": T0 + 600}], "export")) == [OVERDUE]
    assert stage(watch(tmp_path, [{**row(state="cancelled", finished=500), "at": T0 + 600}], "export")) == [
        ("CHECKOUT_DONE", None, "ended", "lane-cancelled"),
    ]


def test_equal_time_completion_wins(tmp_path):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)

    result = both(tmp_path, [row(state="timed-out", finished=600, launch=600, started=0)])

    assert stage(result) == [("CHECKOUT_DONE", None, "ended", "lane-timed-out")]


@pytest.mark.parametrize("terminal_first", [False, True], ids=["running-first", "terminal-first"])
def test_lifecycle_binds_to_its_own_attempt(tmp_path, terminal_first):
    root = tmp_path / "progress"
    write_attempt(root, checkout(), CHECKOUT, reads=READS)
    write_attempt(root, checkout(attempt=2), [(250, M.RUNNER_ACCEPTED), (300, M.CHECKOUT_DONE)], reads=READS)
    write_attempt(root, checkout(attempt=3, runner="codex-cloud"), [(260, M.RUNNER_ACCEPTED), (310, M.CHECKOUT_DONE)],
                  reads=READS)
    write_attempt(root, checkout("lane-b"), CHECKOUT, reads=READS)
    first = [row(), row(started=5)]
    terminal = [row(state="cancelled", finished=240)]
    lanes = [
        *(terminal + first if terminal_first else first + terminal),
        row(attempt=2, started=250), row(attempt=2, started=250),
        row(attempt=3, runner="codex-cloud", started=260, state="reported", finished=590),
        row("lane-b", started=1),
    ]

    result = both(tmp_path, lanes)

    assert verdicts(result) == [
        (1, "claude-cloud", "CHECKOUT_DONE", None, "ended", "lane-cancelled"),
        (1, "claude-cloud", "CHECKOUT_DONE", 380.0, "overdue", "observed-wait-over-budget"),
        (2, "claude-cloud", "CHECKOUT_DONE", 300.0, "overdue", "observed-wait-over-budget"),
        (3, "codex-cloud", "CHECKOUT_DONE", None, "ended", "lane-reported"),
    ]
    report = result.report()
    assert report["input_counts"] == {"rows": 4, "bound": 4, "missing-input": 0, "incompatible-input": 0}
    counts = {key: value for key, value in report["counts"].items() if value}
    assert counts == {"rows": 4, "overdue": 2, "ended": 2}
    assert sum(value for key, value in report["counts"].items() if key != "rows") == report["counts"]["rows"]


def test_report_stays_redacted(tmp_path):
    secret = "/private/token-value"
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)

    result = both(tmp_path, [row(state=secret), row("lane-b", state="reported", finished=500, started=1)])

    text = json.dumps(result.report())
    assert not [leak for leak in (secret, "token-value", "lane-a", "lane-b", "run-1", str(tmp_path)) if leak in text]
    assert [entry["reason"] for entry in result.report()["rows"]] == ["lane-state-unknown", "progress-missing"]


MALFORMED = [
    ("iso-text", "2026-12-10T12:00:00Z"),
    ("future-iso", "2099-01-01T00:00:00Z"),
    ("numeric-text", "1700000000"),
    ("true", True),
    ("false", False),
    ("nan", float("nan")),
    ("infinity", float("inf")),
    ("negative-infinity", float("-inf")),
]
FIELDS = ("started_at", "launch_called_at", "finished_at", "at")


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("value", [case[1] for case in MALFORMED], ids=[case[0] for case in MALFORMED])
@pytest.mark.parametrize("duplicate", [False, True], ids=["single", "duplicate"])
def test_malformed_lifecycle_time_cannot_warn(tmp_path, field, value, duplicate):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)
    write_attempt(tmp_path / "progress", checkout("lane-b"), CHECKOUT, reads=READS)
    lanes = [*([row()] if duplicate else []), {**row(), field: value}, row("lane-b", started=1)]

    result = watch(tmp_path, lanes, "export")

    assert sorted(verdicts(result), key=repr) == [
        (1, "claude-cloud", "CHECKOUT_DONE", 380.0, "overdue", "observed-wait-over-budget"),
        (1, "claude-cloud", None, None, "incompatible-input", "lane-lifecycle-inconsistent"),
    ]
    report = result.report()
    assert report["input_counts"]["rows"] == 2
    assert report["input_counts"]["incompatible-input"] == 1
    assert report["counts"]["overdue"] == 1
    assert str(value) not in json.dumps(report)


SQLITE_MALFORMED = [
    ("started_at", "2026-12-10T12:00:00Z"),
    ("launch_called_at", "2099-01-01T00:00:00Z"),
    ("finished_at", "2026-12-10T12:00:00Z"),
    ("finished_at", float("inf")),
    ("launch_called_at", float("-inf")),
]


@pytest.mark.parametrize(("field", "value"), SQLITE_MALFORMED, ids=[f"{f}={v}" for f, v in SQLITE_MALFORMED])
def test_malformed_lifecycle_time_in_snapshot_cannot_warn(tmp_path, field, value):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)
    write_attempt(tmp_path / "progress", checkout("lane-b"), CHECKOUT, reads=READS)

    result = both(tmp_path, [{**row(), field: value}, row("lane-b", started=1)])

    assert sorted(verdicts(result), key=repr) == [
        (1, "claude-cloud", "CHECKOUT_DONE", 380.0, "overdue", "observed-wait-over-budget"),
        (1, "claude-cloud", None, None, "incompatible-input", "lane-lifecycle-inconsistent"),
    ]


ABSENT = [
    ("running", {}, [OVERDUE]),
    ("null finish and launch", {"finished_at": None, "launch_called_at": None}, [OVERDUE]),
    ("null observation", {"at": None}, [OVERDUE]),
    ("terminal null launch", {"state": "cancelled", "finished_at": T0 + 500, "launch_called_at": None},
     [("CHECKOUT_DONE", None, "ended", "lane-cancelled")]),
]


@pytest.mark.parametrize(("extra", "expected"), [case[1:] for case in ABSENT], ids=[case[0] for case in ABSENT])
def test_absent_or_null_optional_time_is_not_malformed(tmp_path, extra, expected):
    write_attempt(tmp_path / "progress", checkout(), CHECKOUT, reads=READS)
    lanes = [{**row(), **extra}]

    assert stage(watch(tmp_path, lanes, "export")) == expected
    if "at" not in extra:
        assert stage(both(tmp_path, lanes)) == expected
