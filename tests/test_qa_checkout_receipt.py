from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from lib import qa_lane_diagnosis, qa_lane_progress
from lib.qa_lane_progress import (
    CHECKS_DEPS,
    CHECKS_KEYS,
    CHECKS_MAX_ITEMS,
    CHECKS_OUTCOMES,
    CHECKS_RECEIPT_KEYS,
    CHECKS_SETTINGS,
    CHECKS_STATES,
    SERIALIZED_KEYS,
    Attempt,
    CheckoutChecks,
    LaneProgress,
    Milestone,
    ProgressRecorder,
    diagnose,
    last_evidence_at,
    observe_checks,
    parse_observer_field,
    start_class,
    startup_evidence,
)


def _attempt(lane_id: str = "lane-1", attempt: int = 1) -> Attempt:
    return Attempt(lane_id=lane_id, run_id="run-1", attempt=attempt, runner="cursor-cloud")


def _raw(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class _StrSubclass(str):
    pass


def test_checks_state_round_trips_progress_record(tmp_path: Path) -> None:
    receipts = (
        CheckoutChecks(outcome="ok", tools="", files="", deps="present", setting="true"),
        CheckoutChecks(outcome="blocked", tools="1" * CHECKS_MAX_ITEMS, files="", deps="absent", setting="false"),
        CheckoutChecks(outcome="ok", tools="", files="0" * CHECKS_MAX_ITEMS, deps="unchecked", setting="unknown"),
        CheckoutChecks(outcome="blocked", tools="10101010", files="01010101", deps="present", setting="unknown"),
    )
    for index, receipt in enumerate(receipts, start=1):
        attempt = _attempt(lane_id=f"rec-{index}")
        recorder = ProgressRecorder(tmp_path)
        updated = recorder.record_checks(attempt, "recorded", receipt)
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert updated == reloaded
        assert reloaded.checks == "recorded"
        assert reloaded.checks_receipt == receipt

        stored = _raw(recorder.path_for(attempt))
        assert set(stored) == SERIALIZED_KEYS | CHECKS_KEYS
        assert stored["checks"] == "recorded"
        assert set(stored["checks_receipt"]) == CHECKS_RECEIPT_KEYS
        assert stored["checks_receipt"] == dataclasses.asdict(receipt)
        assert parse_observer_field(stored) == ("available", None)

    loaded_by_diagnosis = qa_lane_diagnosis.load_progress(tmp_path)
    assert len(loaded_by_diagnosis) == len(receipts)

    for index, state in enumerate(CHECKS_STATES, start=1):
        if state == "recorded":
            continue
        attempt = _attempt(lane_id=f"state-{index}")
        recorder = ProgressRecorder(tmp_path)
        updated = recorder.record_checks(attempt, state)
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert updated == reloaded
        assert reloaded.checks == state
        assert reloaded.checks_receipt is None

        stored = _raw(recorder.path_for(attempt))
        if state == "unknown":
            assert set(stored) == SERIALIZED_KEYS
        else:
            assert set(stored) == SERIALIZED_KEYS | {"checks"}
            assert stored["checks"] == state
        assert parse_observer_field(stored) == ("available", None)

    sample = receipts[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(sample, "outcome", "blocked")
    progress = LaneProgress(attempt=_attempt(), checks="recorded", checks_receipt=sample)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(progress, "checks", "absent")

    other = _attempt(attempt=2)
    baseline = LaneProgress(attempt=_attempt())
    assert observe_checks(baseline, other, "recorded", sample) == baseline
    bad_state: Any = "bogus"
    with pytest.raises(ValueError):
        observe_checks(baseline, other, bad_state)

    invalid_receipts: list[dict[str, Any]] = [
        {"outcome": "pass", "tools": "1", "files": "1", "deps": "present", "setting": "true"},
        {"outcome": True, "tools": "1", "files": "1", "deps": "present", "setting": "true"},
        {"outcome": _StrSubclass("ok"), "tools": "1", "files": "1", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "2", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "node", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "01\n", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": " 1", "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": 1, "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": _StrSubclass("1"), "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": "/etc/passwd", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": "0\n", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": None, "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "1" * (CHECKS_MAX_ITEMS + 1), "files": "", "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "", "files": "0" * (CHECKS_MAX_ITEMS + 1), "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "1" * 9, "files": "0" * 8, "deps": "present", "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "missing", "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": None, "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": _StrSubclass("present"), "setting": "true"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": True},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": False},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": "yes"},
        {"outcome": "ok", "tools": "1", "files": "1", "deps": "present", "setting": _StrSubclass("true")},
    ]
    for kwargs in invalid_receipts:
        with pytest.raises(ValueError):
            CheckoutChecks(**kwargs)

    invalid_pairs: list[tuple[Any, Any]] = [
        ("bogus", None),
        ("", None),
        (None, None),
        (1, None),
        (True, None),
        (_StrSubclass("absent"), None),
        ("recorded", None),
        ("recorded", dataclasses.asdict(sample)),
        ("absent", sample),
        ("malformed", sample),
        ("unavailable", sample),
        ("not-offered", sample),
        ("unknown", sample),
    ]
    reject_root = tmp_path / "invalid"
    reject_recorder = ProgressRecorder(reject_root)
    reject_attempt = _attempt(lane_id="reject-1")
    for state, payload in invalid_pairs:
        with pytest.raises(ValueError):
            LaneProgress(attempt=reject_attempt, checks=state, checks_receipt=payload)
        with pytest.raises(ValueError):
            observe_checks(baseline, baseline.attempt, state, payload)
        with pytest.raises(ValueError):
            reject_recorder.record_checks(reject_attempt, state, payload)
    assert not reject_recorder.path_for(reject_attempt).exists()

    assert set(CHECKS_OUTCOMES) == {"ok", "blocked"}
    assert set(CHECKS_DEPS) == {"present", "absent", "unchecked"}
    assert set(CHECKS_SETTINGS) == {"true", "false", "unknown"}
    assert set(CHECKS_STATES) == {"recorded", "absent", "malformed", "unavailable", "not-offered", "unknown"}


def test_recorded_checks_never_downgraded(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    first = CheckoutChecks(outcome="ok", tools="11", files="1", deps="present", setting="true")
    second = CheckoutChecks(outcome="blocked", tools="00", files="0", deps="absent", setting="false")

    assert recorder.record_checks(attempt, "unavailable").checks == "unavailable"
    assert recorder.record_checks(attempt, "absent").checks == "absent"
    assert recorder.record_checks(attempt, "unknown").checks == "absent"
    assert ProgressRecorder(tmp_path).load(attempt).checks == "absent"

    recorded = recorder.record_checks(attempt, "recorded", first)
    assert recorded.checks == "recorded"
    assert recorded.checks_receipt == first

    for later_state in ("absent", "malformed", "unavailable", "not-offered", "unknown"):
        assert observe_checks(recorded, attempt, later_state) == recorded
        assert recorder.record_checks(attempt, later_state) == recorded
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert reloaded.checks == "recorded"
        assert reloaded.checks_receipt == first

    assert observe_checks(recorded, attempt, "recorded", second) == recorded
    assert recorder.record_checks(attempt, "recorded", second) == recorded
    reloaded = ProgressRecorder(tmp_path).load(attempt)
    assert reloaded.checks == "recorded"
    assert reloaded.checks_receipt == first

    with pytest.raises(ValueError):
        recorder.record_checks(attempt, "recorded", None)

    recorder.record(attempt, Milestone.CHECKOUT_DONE, 20.0)
    recorder.record_startup_offer(attempt, "requested")
    after_writes = ProgressRecorder(tmp_path).load(attempt)
    assert after_writes.reached == Milestone.CHECKOUT_DONE
    assert after_writes.startup_offer == "requested"
    assert after_writes.checks == "recorded"
    assert after_writes.checks_receipt == first


def test_retention_incomplete_when_checks_entry_dropped(tmp_path: Path) -> None:
    attempt = _attempt()
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    receipt = CheckoutChecks(outcome="ok", tools="101", files="11", deps="present", setting="true")
    recorder.record(attempt, Milestone.CHECKOUT_DONE, 20.0)
    recorder.record_checks(attempt, "recorded", receipt)
    path = recorder.path_for(attempt)
    good = _raw(path)
    assert recorder.retention(attempt) == "complete"

    legacy = {key: value for key, value in good.items() if key not in CHECKS_KEYS}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert recorder.retention(attempt) == "complete"

    for state in ("absent", "malformed", "unavailable", "not-offered"):
        path.write_text(json.dumps(legacy | {"checks": state}), encoding="utf-8")
        assert recorder.retention(attempt) == "complete"

    valid_receipt = dataclasses.asdict(receipt)
    corrupt_payloads: list[dict[str, Any]] = [
        legacy | {"checks": "bogus"},
        legacy | {"checks": None},
        legacy | {"checks": 7},
        legacy | {"checks": True},
        legacy | {"checks": "recorded"},
        legacy | {"checks": "recorded", "checks_receipt": None},
        legacy | {"checks": "recorded", "checks_receipt": []},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"extra": "leak"}},
        legacy | {"checks": "recorded", "checks_receipt": {k: v for k, v in valid_receipt.items() if k != "setting"}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"outcome": "pass"}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"tools": "node"}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"tools": "1" * 9, "files": "1" * 8}},
        legacy | {"checks": "recorded", "checks_receipt": valid_receipt | {"setting": True}},
        legacy | {"checks": "absent", "checks_receipt": valid_receipt},
        legacy | {"checks": "absent", "checks_receipt": None},
        legacy | {"checks_receipt": valid_receipt},
        legacy | {"checks_receipt": None},
    ]
    for payload in corrupt_payloads:
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert recorder.retention(attempt) == "incomplete", payload
        loaded = recorder.load(attempt)
        assert loaded.reached == Milestone.CHECKOUT_DONE
        assert loaded.observed == {Milestone.CHECKOUT_DONE: 20.0}
        assert loaded.checks == "unknown"
        assert loaded.checks_receipt is None

    path.write_text(json.dumps(good | {"host": "leak"}), encoding="utf-8")
    assert parse_observer_field(_raw(path))[1] == "payload keys do not match allowlist"
    assert recorder.retention(attempt) == "incomplete"
    assert recorder.load(attempt) == LaneProgress(attempt=attempt)
    assert not any("leak" in line for line in logs)


def test_checks_state_never_changes_stage(tmp_path: Path) -> None:
    baselines: tuple[tuple[str, tuple[tuple[Milestone, float], ...]], ...] = (
        ("empty", ()),
        ("launch", ((Milestone.LAUNCH_CALLED, 1.0),)),
        ("accepted", ((Milestone.LAUNCH_CALLED, 1.0), (Milestone.RUNNER_ACCEPTED, 2.0))),
        (
            "checkout-started",
            ((Milestone.LAUNCH_CALLED, 1.0), (Milestone.RUNNER_ACCEPTED, 2.0), (Milestone.CHECKOUT_STARTED, 3.0)),
        ),
        (
            "checkout-done",
            (
                (Milestone.LAUNCH_CALLED, 1.0),
                (Milestone.RUNNER_ACCEPTED, 2.0),
                (Milestone.CHECKOUT_STARTED, 3.0),
                (Milestone.CHECKOUT_DONE, 4.0),
            ),
        ),
        (
            "boot-started",
            (
                (Milestone.LAUNCH_CALLED, 1.0),
                (Milestone.RUNNER_ACCEPTED, 2.0),
                (Milestone.CHECKOUT_STARTED, 3.0),
                (Milestone.CHECKOUT_DONE, 4.0),
                (Milestone.BOOT_STARTED, 5.0),
            ),
        ),
        (
            "checkpoint",
            (
                (Milestone.LAUNCH_CALLED, 1.0),
                (Milestone.RUNNER_ACCEPTED, 2.0),
                (Milestone.CHECKOUT_STARTED, 3.0),
                (Milestone.CHECKOUT_DONE, 4.0),
                (Milestone.BOOT_STARTED, 5.0),
                (Milestone.CHECKPOINT, 6.0),
            ),
        ),
    )
    variants: tuple[tuple[qa_lane_progress.ChecksState, CheckoutChecks | None], ...] = (
        ("recorded", CheckoutChecks(outcome="ok", tools="11", files="1", deps="present", setting="true")),
        ("recorded", CheckoutChecks(outcome="blocked", tools="01", files="0", deps="absent", setting="false")),
        ("absent", None),
        ("malformed", None),
        ("unavailable", None),
        ("not-offered", None),
        ("unknown", None),
    )

    for base_name, milestones in baselines:
        for variant_index, (state, receipt) in enumerate(variants):
            lane_dir = tmp_path / f"{base_name}-{variant_index}"
            recorder = ProgressRecorder(lane_dir)
            attempt = _attempt(lane_id=f"{base_name}-{variant_index}")
            for milestone, ts in milestones:
                recorder.record(attempt, milestone, ts)
            before = recorder.load(attempt)
            before_diagnosis = diagnose(before)
            before_start = start_class(before)
            before_last = last_evidence_at(before)
            before_startup = startup_evidence(before)

            recorder.record_checks(attempt, state, receipt)
            after = ProgressRecorder(lane_dir).load(attempt)

            assert after.checks == state
            assert after.checks_receipt == receipt
            assert after.reached == before.reached
            assert after.observed == before.observed
            assert diagnose(after) == before_diagnosis
            assert start_class(after) == before_start
            assert last_evidence_at(after) == before_last
            assert startup_evidence(after) == before_startup
