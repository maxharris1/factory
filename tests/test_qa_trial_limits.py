from __future__ import annotations

import ast
import dataclasses
import errno
import json
import os
import stat
import threading
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from lib import qa_trial_limits as limits
from lib.qa_trial_limits import (
    CLEAN_PAIR,
    LEDGER_FILE,
    LOCK_FILE,
    NEON_PAIR,
    TRIAL_PROVIDERS,
    BudgetApproval,
    LedgerPathError,
    LedgerSnapshot,
    MeterObservation,
    OperatorOptIn,
    PairBudgetApproval,
    PairOptIn,
    PairStopCapability,
    PreflightAuthorization,
    ReservationRecord,
    ReservationStatus,
    StopCapability,
    TrialLedger,
    TrialPair,
    TrialTarget,
    check_launch_budget,
    guarded_launch,
    parse_non_negative_amount,
    parse_positive_amount,
    validate_preflight,
)

REV = "a" * 40
DIGEST = "sha256:" + "b" * 64


class FakeLauncher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Decimal]] = []

    def launch(self, provider: str, worst_case_cost: Decimal) -> str:
        self.calls.append((provider, worst_case_cost))
        return f"arm-{len(self.calls)}"


class FakeMeterProbe:
    def __init__(self, result: object) -> None:
        self.result = result

    def observe(self) -> object:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def good_auth(**changes: object) -> PreflightAuthorization:
    auth = PreflightAuthorization(
        target=TrialTarget(REV, DIGEST),
        opt_in=OperatorOptIn(True, REV, DIGEST),
        approval=BudgetApproval(True, REV, DIGEST, {"claude-cloud": 5, "cursor-cloud": 5}, Decimal("8")),
        meter=MeterObservation(available=True, trustworthy=True),
        stop_capability=StopCapability(frozenset({"claude-cloud", "cursor-cloud"})),
    )
    return dataclasses.replace(auth, **changes)


def approval(**changes: object) -> BudgetApproval:
    return dataclasses.replace(good_auth().approval, **changes)


def test_frozen_limits_match_the_trial_runbook() -> None:
    assert limits.TRIAL_PROVIDERS == ("claude-cloud", "cursor-cloud")
    assert (limits.MAX_ATTEMPTS_PER_PROVIDER, limits.MAX_TOTAL_ATTEMPTS) == (1, 2)
    assert limits.MAX_ARM_TIMEOUT_SECONDS == 1800
    assert (limits.MAX_RESULT_BYTES, limits.MAX_BUNDLE_BYTES) == (1024 * 1024, 500 * 1024 * 1024)


@pytest.mark.parametrize("value", [None, True, False, "5", 0, -1, Decimal("-0.01"), float("nan"), float("inf"), Decimal("NaN"), Decimal("-Infinity"), object()])
def test_parse_positive_amount_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        parse_positive_amount(value)


def test_parse_amounts_accept_exact_numbers() -> None:
    assert parse_positive_amount(0.1) == Decimal("0.1")
    assert parse_positive_amount(3) == Decimal(3)
    assert parse_non_negative_amount(0) == Decimal(0)
    with pytest.raises(ValueError):
        parse_non_negative_amount(-1)


def test_complete_authorization_is_allowed() -> None:
    decision = validate_preflight(good_auth())
    assert decision.allowed and decision.reasons == ()
    assert decision.budget.provider_caps == {"claude-cloud": Decimal(5), "cursor-cloud": Decimal(5)}
    assert decision.budget.total_cap == Decimal(8)


REJECTED = {
    "no-auth": None,
    "no-target": good_auth(target=None),
    "empty-revision": good_auth(target=TrialTarget("", DIGEST)),
    "padded-digest": good_auth(target=TrialTarget(REV, f" {DIGEST}")),
    "no-opt-in": good_auth(opt_in=None),
    "opt-in-off": good_auth(opt_in=OperatorOptIn(False, REV, DIGEST)),
    "opt-in-truthy": good_auth(opt_in=OperatorOptIn(1, REV, DIGEST)),
    "opt-in-other-revision": good_auth(opt_in=OperatorOptIn(True, "c" * 40, DIGEST)),
    "opt-in-other-manifest": good_auth(opt_in=OperatorOptIn(True, REV, "sha256:" + "d" * 64)),
    "no-approval": good_auth(approval=None),
    "unapproved": good_auth(approval=approval(approved=False)),
    "approval-other-revision": good_auth(approval=approval(revision="c" * 40)),
    "approval-other-manifest": good_auth(approval=approval(manifest_digest="x")),
    "caps-not-mapping": good_auth(approval=approval(provider_caps=[("claude-cloud", 5)])),
    "cap-missing": good_auth(approval=approval(provider_caps={"claude-cloud": 5})),
    "cap-unknown-provider": good_auth(approval=approval(provider_caps={"claude-cloud": 5, "cursor-cloud": 5, "other": 5})),
    "cap-none": good_auth(approval=approval(provider_caps={"claude-cloud": None, "cursor-cloud": 5})),
    "cap-bool": good_auth(approval=approval(provider_caps={"claude-cloud": True, "cursor-cloud": 5})),
    "cap-str": good_auth(approval=approval(provider_caps={"claude-cloud": "5", "cursor-cloud": 5})),
    "cap-zero": good_auth(approval=approval(provider_caps={"claude-cloud": 0, "cursor-cloud": 5})),
    "cap-nan": good_auth(approval=approval(provider_caps={"claude-cloud": float("nan"), "cursor-cloud": 5})),
    "total-missing": good_auth(approval=approval(total_cap=None)),
    "total-negative": good_auth(approval=approval(total_cap=-8)),
    "total-inf": good_auth(approval=approval(total_cap=Decimal("Infinity"))),
    "no-meter": good_auth(meter=None),
    "meter-unavailable": good_auth(meter=MeterObservation(available=False, trustworthy=True)),
    "meter-untrusted": good_auth(meter=MeterObservation(available=True, trustworthy=False)),
    "no-stop": good_auth(stop_capability=None),
    "stop-partial": good_auth(stop_capability=StopCapability(frozenset({"claude-cloud"}))),
    "stop-bare-string": good_auth(stop_capability=StopCapability("claude-cloud cursor-cloud")),
    "stop-mapping-false": good_auth(stop_capability=StopCapability({"claude-cloud": False, "cursor-cloud": False})),
    "stop-mapping-true": good_auth(stop_capability=StopCapability({"claude-cloud": True, "cursor-cloud": True})),
}


@pytest.mark.parametrize("auth", REJECTED.values(), ids=REJECTED.keys())
def test_incomplete_authorization_permits_zero_launches(auth: PreflightAuthorization | None) -> None:
    decision = validate_preflight(auth)
    assert not decision.allowed and decision.reasons and decision.budget is None
    launcher = FakeLauncher()
    result = guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=1)
    assert not result.allowed and result.arm_id is None
    assert launcher.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"provider": "other", "worst_case_cost": 1},
        {"provider": "claude-cloud", "worst_case_cost": 0},
        {"provider": "claude-cloud", "worst_case_cost": "1"},
        {"provider": "claude-cloud", "worst_case_cost": True},
        {"provider": "claude-cloud", "worst_case_cost": float("nan")},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("5.01")},
        {"provider": "claude-cloud", "worst_case_cost": 1, "provider_reserved": Decimal("4.5")},
        {"provider": "claude-cloud", "worst_case_cost": 1, "total_reserved": Decimal("7.5")},
        {"provider": "claude-cloud", "worst_case_cost": 1, "provider_reserved": -1},
        {"provider": "claude-cloud", "worst_case_cost": 1, "total_reserved": None},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("5.0000000000000000000000000001")},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("4.0000000000000000000000000001"), "total_reserved": 4},
        {"provider": "claude-cloud", "worst_case_cost": 1, "provider_reserved": Decimal("4.0000000000000000000000000001")},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("1E-1000000"), "provider_reserved": 5},
    ],
)
def test_invalid_or_over_cap_upper_bound_permits_zero_launches(kwargs: dict) -> None:
    launcher = FakeLauncher()
    result = guarded_launch(good_auth(), launcher, **kwargs)
    assert not result.allowed and result.reasons
    assert launcher.calls == []


def test_upper_bound_equal_to_both_caps_launches_once() -> None:
    launcher = FakeLauncher()
    result = guarded_launch(
        good_auth(), launcher, provider="cursor-cloud", worst_case_cost=0.3, provider_reserved=Decimal("4.7"), total_reserved=Decimal("7.7")
    )
    assert result.allowed and result.arm_id == "arm-1" and result.worst_case_cost == Decimal("0.3")
    assert launcher.calls == [("cursor-cloud", Decimal("0.3"))]


def test_approved_caps_are_snapshotted_when_the_approval_is_built() -> None:
    caps = {"claude-cloud": 5, "cursor-cloud": 5}
    auth = good_auth(approval=approval(provider_caps=caps))
    launcher = FakeLauncher()
    assert guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=6).reasons == ("provider-cap-exceeded",)
    caps["claude-cloud"] = 6
    assert not guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=6).allowed
    assert launcher.calls == []


def test_confirmed_stop_providers_are_snapshotted_when_built() -> None:
    confirmed = {"claude-cloud"}
    auth = good_auth(stop_capability=StopCapability(confirmed))
    confirmed.add("cursor-cloud")
    launcher = FakeLauncher()
    assert not guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=1).allowed
    assert launcher.calls == []


def test_check_launch_budget_rejects_a_disallowed_preflight() -> None:
    result = check_launch_budget(validate_preflight(None), provider="claude-cloud", worst_case_cost=1)
    assert not result.allowed


@pytest.mark.parametrize(
    "probe_result",
    [RuntimeError("meter down"), None, MeterObservation(available=True, trustworthy=False), MeterObservation(available=False, trustworthy=True)],
)
def test_meter_probe_failure_permits_zero_launches(probe_result: object) -> None:
    launcher = FakeLauncher()
    result = guarded_launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1, meter_probe=FakeMeterProbe(probe_result))
    assert not result.allowed
    assert launcher.calls == []


def test_fresh_meter_probe_overrides_stale_observation() -> None:
    launcher = FakeLauncher()
    auth = good_auth(meter=None)
    probe = FakeMeterProbe(MeterObservation(available=True, trustworthy=True))
    assert guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=1, meter_probe=probe).allowed
    assert launcher.calls == [("claude-cloud", Decimal(1))]


def test_module_has_no_production_or_live_io_imports() -> None:
    tree = ast.parse(Path(limits.__file__).read_text())
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    banned = ("sqlite3", "lib.db", "subprocess", "socket", "urllib", "http", "lib.qa_runners")
    assert not [n for n in names if n.split(".")[0] in banned or n.startswith(banned)]


class LedgerLauncher(FakeLauncher):
    def __init__(self, result: object = None, on_launch: object = None) -> None:
        super().__init__()
        self.result = result
        self.on_launch = on_launch
        self.lock = threading.Lock()

    def launch(self, provider: str, worst_case_cost: Decimal) -> str:
        with self.lock:
            self.calls.append((provider, worst_case_cost))
            count = len(self.calls)
        if self.on_launch is not None:
            self.on_launch(provider)
        if isinstance(self.result, BaseException):
            raise self.result
        return f"arm-{count}" if self.result is None else self.result


class SimulatedCrash(BaseException):
    pass


def ledger_bytes(path: Path) -> bytes:
    return (path / LEDGER_FILE).read_bytes()


def test_reservation_is_fsynced_and_visible_to_a_fresh_ledger_before_launch(tmp_path: Path) -> None:
    events: list[str] = []
    seen: list[LedgerSnapshot] = []

    def sync(fd: int) -> None:
        os.fsync(fd)
        events.append("fsync")

    def on_launch(provider: str) -> None:
        events.append("launch")
        seen.append(TrialLedger(tmp_path).snapshot())

    result = TrialLedger(tmp_path, sync=sync).launch(good_auth(), LedgerLauncher(on_launch=on_launch), provider="claude-cloud", worst_case_cost=3)

    assert result.allowed and result.arm_id == "arm-1" and result.reservation_id
    assert events == ["fsync", "fsync", "fsync", "launch", "fsync"]
    (before,) = seen
    assert before.reservations[result.reservation_id].status is ReservationStatus.RESERVED
    assert before.provider_reserved["claude-cloud"] == Decimal(3)
    after = TrialLedger(tmp_path).snapshot()
    assert after.reservations[result.reservation_id] == ReservationRecord(result.reservation_id, "claude-cloud", Decimal(3), ReservationStatus.STARTED, arm_id="arm-1")
    assert after.target == TrialTarget(REV, DIGEST) and not after.integrity_uncertain


def _synced_names(tmp_path: Path, ledger_dir: Path, fail_dirs: bool = False) -> tuple[list[str], object]:
    names = {(p.stat().st_dev, p.stat().st_ino): label for p, label in ((ledger_dir, "dir"), (tmp_path, "parent"))}
    events: list[str] = []

    def sync(fd: int) -> None:
        st = os.fstat(fd)
        label = names.get((st.st_dev, st.st_ino), "file")
        if fail_dirs and label != "file":
            raise OSError(5, "I/O error")
        os.fsync(fd)
        events.append(label)

    return events, sync


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh-dir", "left-by-interrupted-initializer"])
def test_ledger_and_directory_names_are_synced_before_launch(tmp_path: Path, fresh: bool) -> None:
    ledger_dir = tmp_path / "trial"
    if fresh:
        TrialLedger(ledger_dir)
    else:
        ledger_dir.mkdir(mode=0o700)
        (ledger_dir / LEDGER_FILE).touch(mode=0o600)
        (ledger_dir / LOCK_FILE).touch(mode=0o600)
    events, sync = _synced_names(tmp_path, ledger_dir)
    launcher = LedgerLauncher(on_launch=lambda provider: events.append("launch"))

    assert TrialLedger(ledger_dir, sync=sync).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1).allowed
    before = events[: events.index("launch")]
    assert {"dir", "parent", "file"} <= set(before)


def test_failed_directory_sync_launches_nothing(tmp_path: Path) -> None:
    ledger_dir = tmp_path / "trial"
    TrialLedger(ledger_dir)
    events, sync = _synced_names(tmp_path, ledger_dir, fail_dirs=True)
    launcher = LedgerLauncher()
    result = TrialLedger(ledger_dir, sync=sync).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1)
    assert result.reasons == ("ledger-write-failed",) and launcher.calls == []


def test_ledger_storage_is_private(tmp_path: Path) -> None:
    ledger_dir = tmp_path / "trial"
    ledger_dir.mkdir(mode=0o755)
    (ledger_dir / LEDGER_FILE).touch(mode=0o644)
    TrialLedger(ledger_dir).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=1)
    assert stat.S_IMODE(ledger_dir.stat().st_mode) == 0o700
    for name in (LEDGER_FILE, LOCK_FILE):
        assert stat.S_IMODE((ledger_dir / name).stat().st_mode) == 0o600


@pytest.mark.parametrize("result", [RuntimeError("boom"), "", " arm ", 42])
def test_failed_start_keeps_its_slot_and_worst_case_cost(tmp_path: Path, result: object) -> None:
    ledger = TrialLedger(tmp_path)
    launcher = LedgerLauncher(result=result)
    first = ledger.launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=4)
    assert not first.allowed and first.arm_id is None
    assert first.reasons in {("launch-failed",), ("launch-arm-id-invalid",)}

    snap = TrialLedger(tmp_path).snapshot()
    record = snap.reservations[first.reservation_id]
    assert record.status is ReservationStatus.FAILED and record.error_type in {"RuntimeError", "InvalidArmId"}
    assert (snap.provider_attempts["claude-cloud"], snap.total_attempts, snap.total_reserved) == (1, 1, Decimal(4))
    assert "boom" not in ledger_bytes(tmp_path).decode()

    retry = TrialLedger(tmp_path).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=1)
    assert retry.reasons == ("provider-limit-reached",)
    peer = TrialLedger(tmp_path).launch(good_auth(), LedgerLauncher(), provider="cursor-cloud", worst_case_cost=5)
    assert peer.reasons == ("total-cap-exceeded",)
    assert len(launcher.calls) == 1


def test_two_attempts_total_then_every_launch_is_refused(tmp_path: Path) -> None:
    launcher = LedgerLauncher()
    assert TrialLedger(tmp_path).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1).allowed
    assert TrialLedger(tmp_path).launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=1).allowed
    for provider in TRIAL_PROVIDERS:
        refused = TrialLedger(tmp_path).launch(good_auth(), launcher, provider=provider, worst_case_cost=1)
        assert refused.reasons == ("provider-limit-reached", "total-limit-reached")
    assert [p for p, _ in launcher.calls] == ["claude-cloud", "cursor-cloud"]


@pytest.mark.parametrize(("cost", "expected_launches"), [(4, 2), (5, 1)])
def test_concurrent_launches_never_exceed_the_limits(tmp_path: Path, cost: int, expected_launches: int) -> None:
    launcher = LedgerLauncher()
    workers = 12
    barrier = threading.Barrier(workers)
    results: list[object] = []

    def race(i: int) -> None:
        ledger = TrialLedger(tmp_path)
        barrier.wait()
        results.append(ledger.launch(good_auth(), launcher, provider=TRIAL_PROVIDERS[i % 2], worst_case_cost=cost))

    threads = [threading.Thread(target=race, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    providers = [p for p, _ in launcher.calls]
    assert len(providers) == expected_launches == sum(r.allowed for r in results)
    assert all(providers.count(p) <= 1 for p in TRIAL_PROVIDERS)
    snap = TrialLedger(tmp_path).snapshot()
    assert not snap.integrity_uncertain and snap.total_attempts == expected_launches
    assert snap.total_reserved == cost * expected_launches <= 8
    assert snap.next_seq == 2 * expected_launches + 1


def test_restart_never_reuses_an_uncertain_reservation(tmp_path: Path) -> None:
    with pytest.raises(SimulatedCrash):
        TrialLedger(tmp_path).launch(good_auth(), LedgerLauncher(result=SimulatedCrash()), provider="claude-cloud", worst_case_cost=5)

    restarted = TrialLedger(tmp_path)
    (record,) = restarted.snapshot().reservations.values()
    assert record.status is ReservationStatus.RESERVED and record.worst_case_cost == Decimal(5)

    launcher = LedgerLauncher()
    assert restarted.launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1).reasons == ("provider-cap-exceeded", "provider-limit-reached")
    assert restarted.launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=4).reasons == ("total-cap-exceeded",)
    assert restarted.launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=3).allowed
    assert restarted.record_failed(record.reservation_id, "SimulatedCrash")
    assert not restarted.record_started(record.reservation_id, "late-arm")
    refused = restarted.launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=Decimal("0.01"))
    assert refused.reasons == ("total-cap-exceeded", "provider-limit-reached", "total-limit-reached")
    assert launcher.calls == [("cursor-cloud", Decimal(3))]


def partial_write(fd: int, data: bytes) -> None:
    os.write(fd, data[: len(data) // 2])
    raise OSError(28, "No space left on device")


def test_interrupted_reservation_write_launches_nothing_and_halts_the_ledger(tmp_path: Path) -> None:
    launcher = LedgerLauncher()
    result = TrialLedger(tmp_path, write=partial_write).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1)
    assert result.reasons == ("ledger-write-failed",) and launcher.calls == []
    partial = ledger_bytes(tmp_path)
    assert partial and not partial.endswith(b"\n")

    snap = TrialLedger(tmp_path).snapshot()
    assert snap.integrity_uncertain and snap.integrity_reasons == ("ledger-tail-incomplete",)
    for provider in TRIAL_PROVIDERS:
        refused = TrialLedger(tmp_path).launch(good_auth(), launcher, provider=provider, worst_case_cost=1)
        assert refused.reasons == ("ledger-integrity-uncertain",)
    assert launcher.calls == [] and ledger_bytes(tmp_path) == partial


def test_failed_fsync_launches_nothing(tmp_path: Path) -> None:
    def failing_sync(fd: int) -> None:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "I/O error")

    launcher = LedgerLauncher()
    result = TrialLedger(tmp_path, sync=failing_sync).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1)
    assert result.reasons == ("ledger-write-failed",) and launcher.calls == []
    assert TrialLedger(tmp_path).snapshot().provider_attempts["claude-cloud"] == 1


def _line(**entry: object) -> bytes:
    return json.dumps({"schema": 1, **entry}).encode() + b"\n"


CORRUPT_TAILS = {
    "no-newline": b'{"schema":1',
    "blank-line": b"\n",
    "bad-utf8": b"\xff\xfe\n",
    "bad-json": b"{not json}\n",
    "nan": b'{"schema":1,"seq":NaN}\n',
    "not-object": b"[1]\n",
    "wrong-schema": _line(schema=2, seq=2, event="launch_started"),
    "seq-gap": _line(seq=5, event="reserve"),
    "seq-float": _line(seq=2.0, event="reserve"),
    "unknown-event": _line(seq=2, event="unknown_event", reservation_id="r", provider="claude-cloud"),
    "bad-reason": _line(seq=2, event="stop_requested", reason="unknown"),
    "bad-trigger": _line(seq=2, event="stop_requested", reason="operator_cancelled", trigger_reservation_id="other"),
    "bad-cost": _line(seq=2, event="reserve", reservation_id="r2", provider="cursor-cloud", worst_case_cost="-1", revision=REV, manifest_digest=DIGEST),
    "float-cost": _line(seq=2, event="reserve", reservation_id="r2", provider="cursor-cloud", worst_case_cost=1.5, revision=REV, manifest_digest=DIGEST),
    "other-target": _line(seq=2, event="reserve", reservation_id="r2", provider="cursor-cloud", worst_case_cost="1", revision="c" * 40, manifest_digest=DIGEST),
    "second-attempt": _line(seq=2, event="reserve", reservation_id="r2", provider="claude-cloud", worst_case_cost="1", revision=REV, manifest_digest=DIGEST),
    "orphan-outcome": _line(seq=2, event="launch_failed", reservation_id="r2", provider="cursor-cloud", error_type="X"),
}


@pytest.mark.parametrize("tail", CORRUPT_TAILS.values(), ids=CORRUPT_TAILS.keys())
def test_corrupt_ledger_keeps_prior_reservations_and_refuses_launches(tmp_path: Path, tail: bytes) -> None:
    with pytest.raises(SimulatedCrash):
        TrialLedger(tmp_path).launch(good_auth(), LedgerLauncher(result=SimulatedCrash()), provider="claude-cloud", worst_case_cost=2)
    with open(tmp_path / LEDGER_FILE, "ab") as f:
        f.write(tail)
    before = ledger_bytes(tmp_path)

    snap = TrialLedger(tmp_path).snapshot()
    assert snap.integrity_uncertain and snap.integrity_reasons
    assert (snap.provider_attempts["claude-cloud"], snap.total_attempts, snap.total_reserved) == (1, 1, Decimal(2))
    (rid,) = snap.reservations
    launcher = LedgerLauncher()
    assert TrialLedger(tmp_path).launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=1).reasons == ("ledger-integrity-uncertain",)
    assert not TrialLedger(tmp_path).record_failed(rid, "RuntimeError")
    assert launcher.calls == [] and ledger_bytes(tmp_path) == before


def test_ledger_target_cannot_drift(tmp_path: Path) -> None:
    launcher = LedgerLauncher()
    assert TrialLedger(tmp_path).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1).allowed
    other = TrialTarget("c" * 40, DIGEST)
    drifted = good_auth(
        target=other,
        opt_in=OperatorOptIn(True, other.revision, DIGEST),
        approval=approval(revision=other.revision),
    )
    assert validate_preflight(drifted).allowed
    assert TrialLedger(tmp_path).launch(drifted, launcher, provider="cursor-cloud", worst_case_cost=1).reasons == ("ledger-target-mismatch",)
    assert len(launcher.calls) == 1


def test_ledger_reserve_runs_preflight_and_meter_probe(tmp_path: Path) -> None:
    launcher = LedgerLauncher()
    ledger = TrialLedger(tmp_path)
    assert ledger.launch(None, launcher, provider="claude-cloud", worst_case_cost=1).reasons == ("preflight-not-allowed",)
    probe = FakeMeterProbe(RuntimeError("meter down"))
    assert not ledger.launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1, meter_probe=probe).allowed
    assert launcher.calls == [] and ledger_bytes(tmp_path) == b""


def test_symlinked_ledger_paths_are_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    with pytest.raises(LedgerPathError):
        TrialLedger(tmp_path / "link")

    for name in (LEDGER_FILE, LOCK_FILE):
        ledger_dir = tmp_path / f"dir-{name}"
        ledger_dir.mkdir()
        (ledger_dir / name).symlink_to(tmp_path / f"elsewhere-{name}")
        with pytest.raises(LedgerPathError):
            TrialLedger(ledger_dir)
        assert not (tmp_path / f"elsewhere-{name}").exists()


@pytest.mark.parametrize("db", ["orch.db", "trial/orch.db", "trial/trial-ledger.jsonl", "trial"])
def test_ledger_cannot_share_a_path_with_orch_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: str) -> None:
    monkeypatch.setenv("ORCH_DB", str(tmp_path / db))
    ledger_dir = tmp_path if db == "orch.db" else tmp_path / "trial"
    with pytest.raises(LedgerPathError):
        TrialLedger(ledger_dir)


def test_ledger_beside_orch_db_tree_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCH_DB", str(tmp_path / "orch" / "orch.db"))
    assert not TrialLedger(tmp_path / "trial").snapshot().integrity_uncertain


class FakeStopper:
    def __init__(self, fail: str | None = None) -> None:
        self.calls: list[tuple[str, str, str | None, limits.StopReason]] = []
        self.fail = fail

    def request_stop(self, reservation_id: str, provider: str, arm_id: str | None, reason: limits.StopReason) -> None:
        self.calls.append((reservation_id, provider, arm_id, reason))
        if reservation_id == self.fail:
            raise RuntimeError("stop unavailable")


def assert_starts_refused(path: Path) -> None:
    ledger = TrialLedger(path)
    launcher = LedgerLauncher()
    before = ledger_bytes(path)
    for provider in TRIAL_PROVIDERS:
        refused = ledger.reserve(good_auth(), provider=provider, worst_case_cost=1)
        assert not refused.allowed and refused.reasons == ("trial-stopped",)
        refused = ledger.launch(good_auth(), launcher, provider=provider, worst_case_cost=1)
        assert not refused.allowed and refused.reasons == ("trial-stopped",)
    assert not launcher.calls and ledger_bytes(path) == before


@pytest.mark.parametrize(
    ("reason", "observation"),
    [
        ("operator_cancelled", {}),
        ("isolation_lost", {}),
        ("provider_outage", {}),
        ("timeout_exceeded", {"elapsed_seconds": 1800.01}),
        ("result_limit_exceeded", {"result_bytes": limits.MAX_RESULT_BYTES + 1}),
        ("bundle_limit_exceeded", {"bundle_bytes": limits.MAX_BUNDLE_BYTES + 1}),
    ],
)
def test_stop_persists_unconfirmed_arm_and_blocks_unused_slot_after_restart(
    tmp_path: Path, reason: str, observation: dict,
) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    stopper = FakeStopper()
    expected = limits.StopReason(reason)
    if observation:
        result = ledger.observe_arm_limits(**observation, reservation_id=rid, stopper=stopper)
    else:
        result = ledger.request_stop(expected, stopper=stopper)
    assert result.stopped and result.persisted and result.unconfirmed_reservations == (rid,)
    assert stopper.calls == [(rid, "claude-cloud", "arm-1", expected)]
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.stopped and snap.stop_requests == (limits.StopRecord(3, expected, rid if observation else None),)
    assert snap.unconfirmed_stops == {rid} and not snap.stop_confirmations
    assert_starts_refused(tmp_path)


def test_stop_before_any_reservation_and_strict_reason(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    with pytest.raises(ValueError):
        ledger.request_stop("operator_cancelled")
    assert not ledger_bytes(tmp_path)
    assert ledger.request_stop(limits.StopReason.ISOLATION_LOST).persisted
    assert_starts_refused(tmp_path)


@pytest.fixture
def started_pair(tmp_path: Path) -> tuple[TrialLedger, list[limits.LaunchBudgetDecision]]:
    ledger = TrialLedger(tmp_path)
    launcher = LedgerLauncher()
    arms = [ledger.launch(good_auth(), launcher, provider=p, worst_case_cost=2) for p in TRIAL_PROVIDERS]
    assert all(arm.allowed for arm in arms)
    return ledger, arms


@pytest.mark.parametrize(
    ("field", "cap", "reason"),
    [
        ("elapsed_seconds", 1800, limits.StopReason.TIMEOUT_EXCEEDED),
        ("result_bytes", 1048576, limits.StopReason.RESULT_LIMIT_EXCEEDED),
        ("bundle_bytes", 524288000, limits.StopReason.BUNDLE_LIMIT_EXCEEDED),
    ],
)
def test_per_arm_boundary(tmp_path: Path, started_pair, field: str, cap: int, reason: limits.StopReason) -> None:
    ledger, arms = started_pair
    rid = arms[1].reservation_id
    stopper = FakeStopper()
    before = ledger_bytes(tmp_path)
    assert not ledger.observe_arm_limits(reservation_id=rid, stopper=stopper, **{field: cap}).stopped
    assert ledger_bytes(tmp_path) == before and not stopper.calls

    result = ledger.observe_arm_limits(reservation_id=rid, stopper=stopper, **{field: cap + 1})
    assert result.stopped and result.persisted
    assert TrialLedger(tmp_path).snapshot().stop_requests == (limits.StopRecord(5, reason, rid),)
    assert stopper.calls == [
        (arm.reservation_id, provider, arm.arm_id, reason) for provider, arm in zip(TRIAL_PROVIDERS, arms, strict=True)
    ]


def test_per_arm_observation_requires_a_started_arm(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    failed = ledger.launch(good_auth(), LedgerLauncher(RuntimeError()), provider="claude-cloud", worst_case_cost=1)
    pending = ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1)
    stopper = FakeStopper()
    before = ledger_bytes(tmp_path)
    with pytest.raises(TypeError):
        ledger.observe_arm_limits(elapsed_seconds=1800, stopper=stopper)
    for rid in ("unknown", failed.reservation_id, pending.reservation_id, ["unhashable"], None):
        with pytest.raises(limits.ArmObservationError) as exc:
            ledger.observe_arm_limits(reservation_id=rid, elapsed_seconds=1800, stopper=stopper)
        assert exc.value.fields == ("reservation_id",) and exc.value.dispatch is None
    assert ledger_bytes(tmp_path) == before and not stopper.calls


FOREIGN = "foreign-arm-9"
MALFORMED = "malformed-peer"


def _assert_no_raw_input(exc: limits.ArmObservationError, path: Path) -> None:
    raw = ledger_bytes(path)
    assert str(exc) == "invalid arm observation: " + ", ".join(exc.fields)
    for value in (FOREIGN, MALFORMED, "not-a-number"):
        assert value not in str(exc) and value.encode() not in raw


@pytest.mark.parametrize(
    ("foreign", "observation", "fields", "reason"),
    [
        (True, {"elapsed_seconds": 5000}, ("reservation_id",), limits.StopReason.TIMEOUT_EXCEEDED),
        (False, {"result_bytes": 10**9, "elapsed_seconds": MALFORMED}, ("elapsed_seconds",), limits.StopReason.RESULT_LIMIT_EXCEEDED),
    ],
    ids=["foreign-reference", "malformed-elapsed"],
)
def test_known_overrun_stops_despite_invalid_peer_field(
    tmp_path: Path, foreign: bool, observation: dict, fields: tuple, reason: limits.StopReason,
) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    stopper = FakeStopper()
    with pytest.raises(limits.ArmObservationError) as exc:
        ledger.observe_arm_limits(reservation_id=FOREIGN if foreign else rid, stopper=stopper, **observation)
    assert exc.value.fields == fields
    dispatch = exc.value.dispatch
    assert dispatch.stopped and dispatch.persisted and dispatch.shutdown_requested == (rid,)
    assert stopper.calls == [(rid, "claude-cloud", "arm-1", reason)]
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.stop_requests == (limits.StopRecord(3, reason, None if foreign else rid),)
    assert snap.unconfirmed_stops == {rid}
    _assert_no_raw_input(exc.value, tmp_path)
    assert_starts_refused(tmp_path)


@pytest.mark.parametrize(
    ("observation", "fields", "reason"),
    [
        ({"elapsed_seconds": 1801, "result_bytes": "not-a-number"}, ("result_bytes",), limits.StopReason.TIMEOUT_EXCEEDED),
        ({"result_bytes": limits.MAX_RESULT_BYTES + 1, "elapsed_seconds": MALFORMED}, ("elapsed_seconds",), limits.StopReason.RESULT_LIMIT_EXCEEDED),
        ({"bundle_bytes": MALFORMED, "elapsed_seconds": 1801, "result_bytes": None}, ("result_bytes", "bundle_bytes"), limits.StopReason.TIMEOUT_EXCEEDED),
        ({"reservation_id": FOREIGN, "elapsed_seconds": 1801}, ("reservation_id",), limits.StopReason.TIMEOUT_EXCEEDED),
        ({"reservation_id": FOREIGN, "result_bytes": limits.MAX_RESULT_BYTES + 1, "elapsed_seconds": MALFORMED}, ("reservation_id", "elapsed_seconds"), limits.StopReason.RESULT_LIMIT_EXCEEDED),
    ],
    ids=["elapsed-over-result-bad", "result-over-elapsed-bad", "elapsed-over-two-bad", "foreign-elapsed-over", "foreign-result-over-elapsed-bad"],
)
def test_invalid_peer_field_order_repeat_and_restart(
    tmp_path: Path, started_pair, observation: dict, fields: tuple, reason: limits.StopReason,
) -> None:
    ledger, arms = started_pair
    a, b = (arm.reservation_id for arm in arms)
    observation = {"reservation_id": a, **observation}
    stopper = FakeStopper()
    for _ in range(2):
        with pytest.raises(limits.ArmObservationError) as exc:
            TrialLedger(tmp_path).observe_arm_limits(stopper=stopper, **observation)
        assert exc.value.fields == fields and exc.value.dispatch.persisted
        assert exc.value.dispatch.shutdown_requested == (a, b)
        _assert_no_raw_input(exc.value, tmp_path)
    assert [call[0] for call in stopper.calls] == [a, b, a, b]
    assert {call[3] for call in stopper.calls} == {reason}

    snap = TrialLedger(tmp_path).snapshot()
    assert snap.stopped and not snap.integrity_uncertain and snap.unconfirmed_stops == {a, b}
    assert len(snap.stop_requests) == 2
    assert TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({a: True, b: False})).confirmed == (a,)
    assert TrialLedger(tmp_path).snapshot().unconfirmed_stops == {b}

    stopper.calls.clear()
    with pytest.raises(limits.ArmObservationError) as exc:
        TrialLedger(tmp_path).observe_arm_limits(stopper=stopper, **observation)
    assert exc.value.dispatch.shutdown_requested == (b,) and [call[0] for call in stopper.calls] == [b]
    assert TrialLedger(tmp_path).snapshot().unconfirmed_stops == {b}
    assert TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({b: False})).confirmed == ()
    assert TrialLedger(tmp_path).snapshot().unconfirmed_stops == {b}
    assert TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({b: True})).confirmed == (b,)
    assert not TrialLedger(tmp_path).snapshot().unconfirmed_stops
    assert_starts_refused(tmp_path)


@pytest.mark.parametrize(
    ("field", "cap"),
    [("elapsed_seconds", 1800), ("result_bytes", limits.MAX_RESULT_BYTES), ("bundle_bytes", limits.MAX_BUNDLE_BYTES)],
)
@pytest.mark.parametrize("invalid", ["foreign", MALFORMED, "not-a-number"])
def test_exact_limit_with_invalid_peer_only_refuses(
    tmp_path: Path, started_pair, field: str, cap: int, invalid: str,
) -> None:
    ledger, arms = started_pair
    rid = arms[0].reservation_id
    observation = {"reservation_id": rid, field: cap}
    if invalid == "foreign":
        observation["reservation_id"], expected = FOREIGN, "reservation_id"
    else:
        expected = "bundle_bytes" if field != "bundle_bytes" else "elapsed_seconds"
        observation[expected] = invalid
    stopper = FakeStopper()
    before = ledger_bytes(tmp_path)
    with pytest.raises(limits.ArmObservationError) as exc:
        ledger.observe_arm_limits(stopper=stopper, **observation)
    assert exc.value.fields == (expected,) and exc.value.dispatch is None
    _assert_no_raw_input(exc.value, tmp_path)
    assert ledger_bytes(tmp_path) == before and not stopper.calls
    assert not TrialLedger(tmp_path).snapshot().stopped


def test_raw_input_probes_cannot_match_reservation_ids(tmp_path: Path, monkeypatch) -> None:
    pinned = iter(uuid.UUID(f"bad00000-0000-4000-8000-00000000000{n}") for n in (1, 2))
    monkeypatch.setattr(limits.uuid, "uuid4", lambda: next(pinned))
    ledger = TrialLedger(tmp_path)
    rid = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    ledger.launch(good_auth(), LedgerLauncher(), provider="cursor-cloud", worst_case_cost=2)
    with pytest.raises(limits.ArmObservationError) as exc:
        ledger.observe_arm_limits(reservation_id=rid, elapsed_seconds=1800, bundle_bytes=MALFORMED, stopper=FakeStopper())
    _assert_no_raw_input(exc.value, tmp_path)


def test_per_arm_limits_are_not_summed(tmp_path: Path, started_pair) -> None:
    ledger, arms = started_pair
    stopper = FakeStopper()
    caps = dict(elapsed_seconds=1800, result_bytes=limits.MAX_RESULT_BYTES, bundle_bytes=limits.MAX_BUNDLE_BYTES)
    before = ledger_bytes(tmp_path)
    for arm in arms:
        assert not ledger.observe_arm_limits(reservation_id=arm.reservation_id, **caps, stopper=stopper).stopped
    assert not stopper.calls and ledger_bytes(tmp_path) == before


def test_per_arm_invalid_values_and_simultaneous_violations(tmp_path: Path, started_pair) -> None:
    ledger, arms = started_pair
    stopper = FakeStopper()
    before = ledger_bytes(tmp_path)
    rid = arms[0].reservation_id
    for value in (True, -1, float("nan"), "0", None):
        with pytest.raises(ValueError):
            ledger.observe_arm_limits(reservation_id=rid, elapsed_seconds=value, stopper=stopper)
    assert not stopper.calls and ledger_bytes(tmp_path) == before
    result = ledger.observe_arm_limits(
        reservation_id=rid, elapsed_seconds=1801, result_bytes=1048577, bundle_bytes=524288001, stopper=stopper,
    )
    assert result.persisted and result.shutdown_requested == tuple(arm.reservation_id for arm in arms)
    assert [call[:3] for call in stopper.calls] == [
        (arm.reservation_id, provider, arm.arm_id) for provider, arm in zip(TRIAL_PROVIDERS, arms, strict=True)
    ]
    stops = ledger.snapshot().stop_requests
    assert all(r.trigger_reservation_id == rid for r in stops)
    assert [r.reason for r in stops] == [
        limits.StopReason.TIMEOUT_EXCEEDED,
        limits.StopReason.RESULT_LIMIT_EXCEEDED,
        limits.StopReason.BUNDLE_LIMIT_EXCEEDED,
    ]


def test_stop_synced_before_dispatch_and_failed_launch_skipped(tmp_path: Path) -> None:
    path = tmp_path / "trial"
    ledger = TrialLedger(path)
    ledger.launch(good_auth(), LedgerLauncher(RuntimeError()), provider="claude-cloud", worst_case_cost=1)
    rid = ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=2).reservation_id
    events, sync = _synced_names(tmp_path, path)
    seen = []

    class InspectStop:
        def request_stop(self, reservation_id, provider, arm_id, reason):
            events.append("stop")
            seen.append(TrialLedger(path).snapshot().unconfirmed_stops)

    result = TrialLedger(path, sync=sync).request_stop(limits.StopReason.PROVIDER_OUTAGE, stopper=InspectStop())
    assert result.shutdown_requested == (rid,) and seen == [{rid}]
    assert events[-1] == "stop" and {"parent", "dir", "file"} <= set(events[:-1])


class FakeTerminalObserver:
    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.calls = []

    def confirm_stopped(self, reservation_id: str, provider: str, arm_id: str | None) -> object:
        self.calls.append((reservation_id, provider, arm_id))
        answer = self.answers[reservation_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_safe_summary_reveals_only_totals(tmp_path: Path) -> None:
    class PrivateLaunchError(Exception):
        pass

    path = tmp_path / "private-evidence"
    ledger = TrialLedger(path)
    launcher = LedgerLauncher("private-arm")
    started = ledger.launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=Decimal("1.25"))
    launcher.result = PrivateLaunchError("private-account")
    failed = ledger.launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=2)
    stopper = FakeStopper()
    ledger.request_stop(limits.StopReason.PROVIDER_OUTAGE, stopper=stopper, trigger_reservation_id=started.reservation_id)
    snapshot = ledger.snapshot()
    assert snapshot.reservations[failed.reservation_id].error_type == "PrivateLaunchError"
    before = ledger_bytes(path), launcher.calls.copy(), stopper.calls.copy()

    summary = limits.safe_summary(snapshot)
    assert summary == {
        "revision": REV,
        "manifest_digest": DIGEST,
        "attempts": {"total": "2/2", "claude-cloud": "1/1", "cursor-cloud": "1/1", "failed_starts": 1},
        "spend": {
            "reserved_worst_case": {"total": "3.25", "claude-cloud": "1.25", "cursor-cloud": "2"},
            "measured": "unknown",
        },
        "limits": {"timeout_seconds": 1800, "result_bytes": 1048576, "bundle_bytes": 524288000},
        "stopped": True,
        "stop_reasons": ["provider_outage"],
        "unconfirmed_stop_count": 1,
        "integrity_uncertain": False,
        "escalation_required": True,
    }
    encoded = json.dumps(summary)
    for private in (*snapshot.reservations, started.arm_id, "PrivateLaunchError", "private-account", str(path)):
        assert private not in encoded
    assert (ledger_bytes(path), launcher.calls, stopper.calls) == before


def test_safe_summary_restricts_target_to_hashes() -> None:
    target = TrialTarget("private-account@host", "private/evidence")
    summary = limits.safe_summary(LedgerSnapshot(target=target))
    assert summary["revision"] is None and summary["manifest_digest"] is None
    for digest in ("c" * 64, ":".join(["d" * 16] * 4)):
        summary = limits.safe_summary(LedgerSnapshot(target=TrialTarget(REV, digest)))
        assert summary["manifest_digest"] == digest


def test_safe_summary_marks_escalation(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    empty = limits.safe_summary(ledger.snapshot())
    assert empty["revision"] is None and empty["manifest_digest"] is None
    assert empty["attempts"] == {"total": "0/2", "claude-cloud": "0/1", "cursor-cloud": "0/1", "failed_starts": 0}
    assert not empty["stopped"] and not empty["escalation_required"]
    rid = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=1).reservation_id
    ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    assert limits.safe_summary(ledger.snapshot())["escalation_required"]
    ledger.confirm_stop(FakeTerminalObserver({rid: True}))
    confirmed = limits.safe_summary(ledger.snapshot())
    assert confirmed["stopped"] and not confirmed["escalation_required"]
    assert confirmed["unconfirmed_stop_count"] == 0
    with ledger.ledger_path.open("ab") as stream:
        stream.write(b"private-evidence")
    uncertain = limits.safe_summary(ledger.snapshot())
    assert uncertain["integrity_uncertain"] and uncertain["escalation_required"]
    assert "private-evidence" not in json.dumps(uncertain)


def test_shutdown_errors_do_not_skip_peers_and_only_terminal_observation_confirms(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    started = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    pending = ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1).reservation_id
    reason = limits.StopReason.ISOLATION_LOST
    stopper = FakeStopper(fail=started)
    result = ledger.request_stop(reason, stopper=stopper)
    assert result.shutdown_errors == (started,)
    assert stopper.calls == [(started, "claude-cloud", "arm-1", reason), (pending, "cursor-cloud", None, reason)]
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.stopped and snap.stop_requests == (limits.StopRecord(4, reason),)
    assert snap.unconfirmed_stops == {started, pending}
    assert_starts_refused(tmp_path)
    for answer in (False, None, 1, "true", RuntimeError()):
        observed = ledger.confirm_stop(FakeTerminalObserver({started: answer, pending: answer}))
        assert not observed.confirmed and set(observed.unconfirmed) == {started, pending}
        assert TrialLedger(tmp_path).snapshot() == snap

    observer = FakeTerminalObserver({started: RuntimeError(), pending: True})
    observed = ledger.confirm_stop(observer)
    assert observer.calls == [(started, "claude-cloud", "arm-1"), (pending, "cursor-cloud", None)]
    assert observed.confirmed == (pending,) and observed.unconfirmed == (started,)
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.unconfirmed_stops == {started}
    assert snap.stop_confirmations == {pending: limits.StopConfirmation(5, pending, "cursor-cloud", None)}
    assert not ledger.record_failed(pending, "Error")
    retry = FakeStopper()
    ledger.request_stop(reason, stopper=retry)
    assert retry.calls == [(started, "claude-cloud", "arm-1", reason)]
    assert not ledger.confirm_stop(FakeTerminalObserver({started: True})).unconfirmed
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.stopped and not snap.unconfirmed_stops and snap.total_reserved == 3
    assert set(snap.stop_confirmations) == {started, pending}
    assert_starts_refused(tmp_path)


@pytest.mark.parametrize("failure", ["corrupt", "write", "partial", "sync", "directory"])
def test_stop_persistence_failure_still_dispatches_and_refuses_unused_slot(tmp_path: Path, failure: str) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    if failure == "corrupt":
        with ledger.ledger_path.open("ab") as f:
            f.write(b"{")
    before = ledger_bytes(tmp_path)

    def write(fd: int, data: bytes) -> None:
        if failure == "partial":
            os.write(fd, data[:10])
        if failure in ("write", "partial"):
            raise OSError("out of space")
        os.write(fd, data)

    def sync(fd: int) -> None:
        if failure == ("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "sync"):
            raise OSError("sync failed")
        os.fsync(fd)

    stopper = FakeStopper()
    reason = limits.StopReason.OPERATOR_CANCELLED
    result = TrialLedger(tmp_path, write=write, sync=sync).request_stop(reason, stopper=stopper)
    assert result.stopped and not result.persisted and result.reasons
    assert result.unconfirmed_reservations == (rid,)
    assert stopper.calls == [(rid, "claude-cloud", "arm-1", reason)]
    if failure == "corrupt":
        assert ledger_bytes(tmp_path) == before
    restarted = TrialLedger(tmp_path)
    snapshot = restarted.snapshot()
    assert snapshot.unconfirmed_stops == {rid}
    assert limits.safe_summary(snapshot)["stop_reasons"] == ["operator_cancelled"]
    assert not restarted.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1).allowed


@pytest.mark.parametrize("stopper_fails", [True, False])
def test_stop_during_launch_also_targets_returned_arm(tmp_path: Path, stopper_fails: bool) -> None:
    stopper = FakeStopper()
    reason = limits.StopReason.PROVIDER_OUTAGE

    def cancel(provider: str) -> None:
        result = TrialLedger(tmp_path).request_stop(reason, stopper=stopper)
        if stopper_fails:
            stopper.fail = result.shutdown_requested[0]

    result = TrialLedger(tmp_path).launch(
        good_auth(), LedgerLauncher(on_launch=cancel), provider="claude-cloud", worst_case_cost=1, stopper=stopper,
    )
    rid = result.reservation_id
    assert not result.allowed and result.reasons[0] == "trial-stopped-during-launch"
    assert ("shutdown-request-failed" in result.reasons) == stopper_fails
    assert stopper.calls == [(rid, "claude-cloud", None, reason), (rid, "claude-cloud", "arm-1", reason)]
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.reservations[rid].arm_id == result.arm_id == "arm-1"
    assert snap.unconfirmed_stops == {rid} and not snap.integrity_uncertain
    assert_starts_refused(tmp_path)


def test_stale_terminal_observation_cannot_confirm_a_new_arm(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1).reservation_id
    ledger.request_stop(limits.StopReason.ISOLATION_LOST, stopper=FakeStopper())

    class RacingObserver:
        def confirm_stopped(self, reservation_id, provider, arm_id):
            TrialLedger(tmp_path).record_started(reservation_id, "new-arm")
            return True

    result = ledger.confirm_stop(RacingObserver())
    assert not result.confirmed and result.unconfirmed == (rid,)
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.reservations[rid].arm_id == "new-arm" and not snap.stop_confirmations


@pytest.mark.parametrize("invalid", ["premature", "provider", "arm", "missing-arm", "failed", "duplicate", "started", "failure", "reserve"])
def test_replay_rejects_invalid_stop_transitions(tmp_path: Path, invalid: str) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider="claude-cloud", worst_case_cost=2).reservation_id
    if invalid == "failed":
        assert ledger.record_failed(rid, "Error")
    if invalid != "premature":
        ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    if invalid in ("duplicate", "started", "failure"):
        assert ledger.confirm_stop(FakeTerminalObserver({rid: True})).confirmed == (rid,)
    snap = ledger.snapshot()
    tail = dict(seq=snap.next_seq, reservation_id=rid, provider="claude-cloud", event="stop_confirmed", arm_id=None)
    if invalid == "provider":
        tail.update(provider="cursor-cloud")
    elif invalid == "arm":
        tail.update(arm_id="other")
    elif invalid == "missing-arm":
        del tail["arm_id"]
    elif invalid == "started":
        tail.update(event="launch_started", arm_id="late")
    elif invalid == "failure":
        tail.update(event="launch_failed", error_type="Error")
    elif invalid == "reserve":
        tail.update(event="reserve", reservation_id="r2", provider="cursor-cloud", worst_case_cost="1", revision=REV, manifest_digest=DIGEST)
    with ledger.ledger_path.open("ab") as f:
        f.write(_line(**tail))
    replay = TrialLedger(tmp_path).snapshot()
    assert replay.integrity_reasons == (("record-after-stop",) if invalid == "reserve" else ("record-transition-invalid",))
    assert replay.reservations == snap.reservations and replay.unconfirmed_stops == snap.unconfirmed_stops


def test_confirmed_pending_reservation_cannot_hide_late_arm(tmp_path: Path) -> None:
    stopper = FakeStopper()
    reason = limits.StopReason.OPERATOR_CANCELLED

    def cancel_and_confirm(provider: str) -> None:
        other = TrialLedger(tmp_path)
        (rid,) = other.request_stop(reason, stopper=stopper).unconfirmed_reservations
        other.confirm_stop(FakeTerminalObserver({rid: True}))

    result = TrialLedger(tmp_path).launch(
        good_auth(), LedgerLauncher(on_launch=cancel_and_confirm), provider="claude-cloud", worst_case_cost=1, stopper=stopper,
    )
    snap = TrialLedger(tmp_path).snapshot()
    rid = result.reservation_id
    assert not result.allowed and not snap.integrity_uncertain
    assert snap.reservations[rid].arm_id == "arm-1" and snap.unconfirmed_stops == {rid}
    assert stopper.calls[-1] == (rid, "claude-cloud", "arm-1", reason)
    assert [json.loads(line)["event"] for line in ledger_bytes(tmp_path).splitlines()].count("stop_confirmed") == 1


@pytest.mark.parametrize("confirm_pending", [True, False])
@pytest.mark.parametrize("with_stopper", [False, True])
def test_separate_api_tracks_late_start(tmp_path: Path, confirm_pending: bool, with_stopper: bool) -> None:
    provider = "claude-cloud"
    reason = limits.StopReason.OPERATOR_CANCELLED
    ledger = TrialLedger(tmp_path)
    reservation = ledger.reserve(good_auth(), provider=provider, worst_case_cost=2)
    rid = reservation.reservation_id
    stopper = FakeStopper()

    def cancel(provider: str) -> None:
        TrialLedger(tmp_path).request_stop(reason, stopper=stopper)
        assert stopper.calls == [(rid, provider, None, reason)]
        if confirm_pending:
            observer = FakeTerminalObserver({rid: True})
            assert TrialLedger(tmp_path).confirm_stop(observer).confirmed == (rid,)
            assert observer.calls == [(rid, provider, None)]

    arm = LedgerLauncher(on_launch=cancel).launch(provider, reservation.worst_case_cost)
    assert ledger.record_started(rid, arm, stopper=stopper if with_stopper else None)
    assert stopper.calls[1:] == ([(rid, provider, arm, reason)] if with_stopper else [])
    event = json.loads(ledger_bytes(tmp_path).splitlines()[-1])["event"]
    assert event == ("late_arm_discovered" if confirm_pending else "launch_started")
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.reservations[rid] == ReservationRecord(rid, provider, Decimal(2), ReservationStatus.STARTED, arm)
    assert snap.unconfirmed_stops == {rid} and not snap.stop_confirmations
    summary = limits.safe_summary(snap)
    assert summary["unconfirmed_stop_count"] == 1 and summary["escalation_required"]
    assert_starts_refused(tmp_path)

    retry = FakeStopper()
    ledger.request_stop(reason, stopper=retry)
    assert retry.calls == [(rid, provider, arm, reason)]
    observer = FakeTerminalObserver({rid: False})
    assert ledger.confirm_stop(observer).unconfirmed == (rid,)
    observer.answers[rid] = True
    assert ledger.confirm_stop(observer).confirmed == (rid,)
    assert observer.calls == [(rid, provider, arm)] * 2
    assert not TrialLedger(tmp_path).snapshot().unconfirmed_stops


@pytest.mark.parametrize("late", [True, False])
def test_separate_api_start_survives_restarts_and_repeated_notifications(tmp_path: Path, late: bool) -> None:
    provider = "claude-cloud"
    reason = limits.StopReason.ISOLATION_LOST
    rid = TrialLedger(tmp_path).reserve(good_auth(), provider=provider, worst_case_cost=2).reservation_id
    if late:
        TrialLedger(tmp_path).request_stop(reason)
        assert TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({rid: True})).confirmed == (rid,)
    assert TrialLedger(tmp_path).record_started(rid, "arm-1")
    snap = TrialLedger(tmp_path).snapshot()
    assert snap.stopped == late
    assert snap.unconfirmed_stops == ({rid} if late else set())

    def assert_repeats_ignored() -> None:
        before = ledger_bytes(tmp_path)
        stopper = FakeStopper()
        for arm in ("arm-1", "other"):
            assert not TrialLedger(tmp_path).record_started(rid, arm, stopper=stopper)
            assert ledger_bytes(tmp_path) == before and not stopper.calls

    assert_repeats_ignored()
    stopper = FakeStopper()
    TrialLedger(tmp_path).request_stop(reason, stopper=stopper)
    assert stopper.calls == [(rid, provider, "arm-1", reason)]
    assert TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({rid: True})).confirmed == (rid,)
    assert_repeats_ignored()
    final = TrialLedger(tmp_path).snapshot()
    assert not final.integrity_uncertain and not final.unconfirmed_stops
    assert final.stop_confirmations[rid].arm_id == "arm-1"
    assert [stop.reason for stop in final.stop_requests] == [reason] * (2 if late else 1)
    assert final.total_attempts == 1 and final.total_reserved == 2
    assert final.provider_attempts == {"claude-cloud": 1, "cursor-cloud": 0}
    assert_starts_refused(tmp_path)


@pytest.mark.parametrize("interrupted", ["request_stop", "confirm_stop", "record_started"])
def test_late_start_requests_shutdown_after_partial_write(tmp_path: Path, interrupted: str) -> None:
    provider = "claude-cloud"
    reason = limits.StopReason.OPERATOR_CANCELLED
    rid = TrialLedger(tmp_path).reserve(good_auth(), provider=provider, worst_case_cost=1).reservation_id
    broken = TrialLedger(tmp_path, write=partial_write)
    stopper = FakeStopper()
    if interrupted == "request_stop":
        assert not broken.request_stop(reason, stopper=stopper).persisted
    else:
        TrialLedger(tmp_path).request_stop(reason, stopper=stopper)
        observer = FakeTerminalObserver({rid: True})
        if interrupted == "confirm_stop":
            assert not broken.confirm_stop(observer).confirmed
        else:
            assert TrialLedger(tmp_path).confirm_stop(observer).confirmed == (rid,)
            assert not broken.record_started(rid, "arm-1")

    before = ledger_bytes(tmp_path)
    assert TrialLedger(tmp_path).snapshot().integrity_reasons == ("ledger-tail-incomplete",)
    assert not TrialLedger(tmp_path).record_started(rid, "arm-1", stopper=stopper)
    assert stopper.calls == [(rid, provider, None, reason), (rid, provider, "arm-1", reason)]
    assert ledger_bytes(tmp_path) == before


def test_late_start_requests_shutdown_even_if_recording_fails(tmp_path: Path) -> None:
    def fail_write(fd: int, data: bytes) -> None:
        raise OSError("out of space")

    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1).reservation_id
    reason = limits.StopReason.OPERATOR_CANCELLED
    ledger.request_stop(reason)
    ledger.confirm_stop(FakeTerminalObserver({rid: True}))
    stopper = FakeStopper()
    assert not TrialLedger(tmp_path, write=fail_write).record_started(rid, "late", stopper=stopper)
    assert stopper.calls == [(rid, "cursor-cloud", "late", reason)]
    assert ledger.record_started(rid, "late")
    assert ledger.snapshot().unconfirmed_stops == {rid}


@pytest.mark.parametrize("invalid", ["", " padded ", 42])
def test_record_outcome_rejects_invalid_identifiers(tmp_path: Path, invalid: object) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider="claude-cloud", worst_case_cost=1).reservation_id
    before = ledger_bytes(tmp_path)
    assert not ledger.record_started(rid, invalid)
    assert not ledger.record_failed(rid, invalid)
    assert ledger_bytes(tmp_path) == before
    assert not TrialLedger(tmp_path).snapshot().integrity_uncertain


def test_stop_between_reservation_and_launch_prevents_launcher_call(tmp_path: Path) -> None:
    class CancelAfterReservation(TrialLedger):
        def reserve(self, *args, **kwargs):
            decision = super().reserve(*args, **kwargs)
            TrialLedger(tmp_path).request_stop(limits.StopReason.ISOLATION_LOST, stopper=FakeStopper())
            return decision

    launcher = LedgerLauncher()
    result = CancelAfterReservation(tmp_path).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1)
    assert not result.allowed and result.reasons == ("trial-stopped",)
    assert not launcher.calls and TrialLedger(tmp_path).snapshot().total_reserved == 1


def test_no_stopper_leaves_all_arms_unconfirmed_and_observer_requires_a_stop(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1).reservation_id
    observer = FakeTerminalObserver({rid: True})
    assert not ledger.confirm_stop(observer).confirmed and not observer.calls
    result = ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED)
    assert result.shutdown_errors == result.unconfirmed_reservations == (rid,)
    assert not result.shutdown_requested
    assert TrialLedger(tmp_path).snapshot().unconfirmed_stops == {rid}


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
@pytest.mark.parametrize("mode", ["zero-bytes", "partial-10-bytes"])
def test_unrecorded_launch_overrun_stops_and_retains_unresolved_state(
    tmp_path: Path, provider: str, mode: str,
) -> None:
    writes = 0

    def fail_second_write(fd: int, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            if mode == "partial-10-bytes":
                os.write(fd, data[:10])
            raise OSError(28, "No space left on device")
        limits._write_all(fd, data)

    launcher = LedgerLauncher()
    launch_result = TrialLedger(tmp_path, write=fail_second_write).launch(
        good_auth(), launcher, provider=provider, worst_case_cost=2,
    )
    rid = launch_result.reservation_id
    assert launch_result.allowed and launch_result.arm_id == "arm-1" and rid
    assert launch_result.reasons == ("ledger-outcome-unrecorded",)

    reopened = TrialLedger(tmp_path)
    before_stop = reopened.snapshot()
    assert before_stop.reservations[rid] == ReservationRecord(rid, provider, Decimal(2), ReservationStatus.RESERVED)
    assert before_stop.integrity_uncertain == (mode == "partial-10-bytes")
    raw_before_stop = ledger_bytes(tmp_path)

    stopper = FakeStopper()
    result = reopened.observe_arm_limits(reservation_id=rid, elapsed_seconds=99999, stopper=stopper)
    assert result.stopped and result.persisted == (mode == "zero-bytes")
    assert result.reasons == (() if mode == "zero-bytes" else ("ledger-tail-incomplete",))
    assert result.shutdown_requested == (rid,) and not result.shutdown_errors
    assert result.unconfirmed_reservations == (rid,)
    assert stopper.calls == [(rid, provider, None, limits.StopReason.TIMEOUT_EXCEEDED)]
    if mode == "partial-10-bytes":
        assert ledger_bytes(tmp_path) == raw_before_stop
        marker = tmp_path / "stop-failed-timeout_exceeded"
        assert marker.exists() and stat.S_IMODE(marker.stat().st_mode) == 0o600

    restarted = TrialLedger(tmp_path)
    snap = restarted.snapshot()
    assert snap.stopped and snap.unconfirmed_stops == {rid}
    assert snap.reservations[rid].status is ReservationStatus.RESERVED and snap.reservations[rid].arm_id is None
    if mode == "zero-bytes":
        assert not snap.integrity_uncertain and snap.failed_stop_reasons == ()
        assert snap.stop_requests == (limits.StopRecord(2, limits.StopReason.TIMEOUT_EXCEEDED, rid),)
    else:
        assert snap.integrity_uncertain and snap.stop_requests == ()
        assert snap.failed_stop_reasons == (limits.StopReason.TIMEOUT_EXCEEDED,)
        assert snap.failed_stop_reason is limits.StopReason.TIMEOUT_EXCEEDED

    summary = limits.safe_summary(snap)
    assert summary["stopped"] is True and summary["stop_reasons"] == ["timeout_exceeded"]
    assert summary["unconfirmed_stop_count"] == 1
    assert summary["integrity_uncertain"] == (mode == "partial-10-bytes")
    assert summary["escalation_required"] is True

    other_provider = "cursor-cloud" if provider == "claude-cloud" else "claude-cloud"
    expected_refusal = ("trial-stopped",) if mode == "zero-bytes" else ("ledger-integrity-uncertain",)
    peer_launcher = LedgerLauncher()
    for target_provider in (other_provider, provider):
        assert restarted.reserve(good_auth(), provider=target_provider, worst_case_cost=1).reasons == expected_refusal
        assert restarted.launch(good_auth(), peer_launcher, provider=target_provider, worst_case_cost=1).reasons == expected_refusal
    assert not peer_launcher.calls

    assert not restarted.confirm_stop(FakeTerminalObserver({rid: False})).confirmed
    assert TrialLedger(tmp_path).snapshot().unconfirmed_stops == {rid}

    observer = FakeTerminalObserver({rid: True})
    confirmed = restarted.confirm_stop(observer)
    if mode == "zero-bytes":
        assert confirmed.confirmed == (rid,) and confirmed.unconfirmed == ()
        assert observer.calls == [(rid, provider, None)]
        final = TrialLedger(tmp_path).snapshot()
        assert final.stopped and not final.unconfirmed_stops
        assert not limits.safe_summary(final)["escalation_required"]
        assert_starts_refused(tmp_path)
    else:
        assert confirmed.confirmed == () and confirmed.unconfirmed == (rid,)
        assert confirmed.reasons == ("ledger-tail-incomplete",) and not observer.calls
        final = TrialLedger(tmp_path).snapshot()
        assert final.unconfirmed_stops == {rid} and limits.safe_summary(final)["escalation_required"]
        assert ledger_bytes(tmp_path) == raw_before_stop


def test_pending_failed_and_intact_observations(tmp_path: Path) -> None:
    intact_dir = tmp_path / "intact"
    ledger = TrialLedger(intact_dir)
    rid = ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    stopper = FakeStopper()
    before = ledger_bytes(intact_dir)
    for _ in range(2):
        ok = ledger.observe_arm_limits(
            reservation_id=rid,
            elapsed_seconds=limits.MAX_ARM_TIMEOUT_SECONDS,
            result_bytes=limits.MAX_RESULT_BYTES,
            bundle_bytes=limits.MAX_BUNDLE_BYTES,
            stopper=stopper,
        )
        assert not ok.stopped and not ok.persisted and ok.reasons == ()
    assert not stopper.calls and ledger_bytes(intact_dir) == before

    over = ledger.observe_arm_limits(reservation_id=rid, elapsed_seconds=1801, stopper=stopper)
    assert over.stopped and over.persisted and over.shutdown_requested == (rid,)
    repeat_over = ledger.observe_arm_limits(reservation_id=rid, result_bytes=limits.MAX_RESULT_BYTES + 1, stopper=stopper)
    assert repeat_over.stopped and repeat_over.persisted and repeat_over.shutdown_requested == (rid,)
    after_stops = ledger_bytes(intact_dir)
    repeat_within = ledger.observe_arm_limits(reservation_id=rid, elapsed_seconds=10, stopper=stopper)
    assert repeat_within.stopped and repeat_within.persisted and repeat_within.reasons == ()
    assert repeat_within.unconfirmed_reservations == (rid,)
    assert ledger_bytes(intact_dir) == after_stops
    assert [call[3] for call in stopper.calls] == [
        limits.StopReason.TIMEOUT_EXCEEDED,
        limits.StopReason.RESULT_LIMIT_EXCEEDED,
    ]
    assert [r.trigger_reservation_id for r in TrialLedger(intact_dir).snapshot().stop_requests] == [rid, rid]

    corrupt_dir = tmp_path / "corrupt"
    corrupt_ledger = TrialLedger(corrupt_dir)
    corrupt_rid = corrupt_ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    with corrupt_ledger.ledger_path.open("ab") as stream:
        stream.write(b"{")
    corrupt_raw = ledger_bytes(corrupt_dir)
    corrupt_stopper = FakeStopper()
    first_corrupt = TrialLedger(corrupt_dir).observe_arm_limits(
        reservation_id=corrupt_rid, elapsed_seconds=1801, stopper=corrupt_stopper,
    )
    second_corrupt = TrialLedger(corrupt_dir).observe_arm_limits(
        reservation_id=corrupt_rid,
        result_bytes=limits.MAX_RESULT_BYTES + 1,
        bundle_bytes=limits.MAX_BUNDLE_BYTES + 1,
        stopper=corrupt_stopper,
    )
    assert first_corrupt.stopped and not first_corrupt.persisted and first_corrupt.reasons == ("ledger-tail-incomplete",)
    assert second_corrupt.stopped and not second_corrupt.persisted and second_corrupt.reasons == ("ledger-tail-incomplete",)
    corrupt_snap = TrialLedger(corrupt_dir).snapshot()
    assert corrupt_snap.failed_stop_reasons == (
        limits.StopReason.TIMEOUT_EXCEEDED,
        limits.StopReason.RESULT_LIMIT_EXCEEDED,
        limits.StopReason.BUNDLE_LIMIT_EXCEEDED,
    )
    corrupt_summary = limits.safe_summary(corrupt_snap)
    assert corrupt_summary["stop_reasons"] == ["timeout_exceeded", "result_limit_exceeded", "bundle_limit_exceeded"]
    assert corrupt_summary["escalation_required"] is True
    assert ledger_bytes(corrupt_dir) == corrupt_raw

    pending_dir = tmp_path / "pending"
    pending_ledger = TrialLedger(pending_dir)
    pending_rid = pending_ledger.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=2).reservation_id
    pending_before = ledger_bytes(pending_dir)
    pending_stopper = FakeStopper()
    with pytest.raises(limits.ArmObservationError) as exc:
        pending_ledger.observe_arm_limits(reservation_id=pending_rid, elapsed_seconds=1800, stopper=pending_stopper)
    assert exc.value.fields == ("reservation_id",) and exc.value.dispatch is None
    assert not pending_stopper.calls and ledger_bytes(pending_dir) == pending_before

    pending_over = pending_ledger.observe_arm_limits(reservation_id=pending_rid, elapsed_seconds=1801, stopper=pending_stopper)
    assert pending_over.stopped and pending_over.persisted and pending_over.shutdown_requested == (pending_rid,)
    assert pending_stopper.calls == [(pending_rid, "cursor-cloud", None, limits.StopReason.TIMEOUT_EXCEEDED)]
    pending_snap = TrialLedger(pending_dir).snapshot()
    assert pending_snap.stop_requests == (limits.StopRecord(2, limits.StopReason.TIMEOUT_EXCEEDED, pending_rid),)
    assert pending_snap.unconfirmed_stops == {pending_rid}
    with pytest.raises(limits.ArmObservationError) as exc:
        pending_ledger.observe_arm_limits(
            reservation_id=pending_rid, elapsed_seconds=1801, bundle_bytes=MALFORMED, stopper=pending_stopper,
        )
    assert exc.value.fields == ("bundle_bytes",) and exc.value.dispatch is not None and exc.value.dispatch.persisted
    assert TrialLedger(pending_dir).snapshot().stop_requests[-1].trigger_reservation_id == pending_rid
    _assert_no_raw_input(exc.value, pending_dir)
    assert_starts_refused(pending_dir)
    assert pending_ledger.confirm_stop(FakeTerminalObserver({pending_rid: True})).confirmed == (pending_rid,)
    assert not TrialLedger(pending_dir).snapshot().unconfirmed_stops

    failed_dir = tmp_path / "failed"
    failed_ledger = TrialLedger(failed_dir)
    failed_rid = failed_ledger.launch(
        good_auth(), LedgerLauncher(RuntimeError("boom")), provider="claude-cloud", worst_case_cost=2,
    ).reservation_id
    peer_rid = failed_ledger.launch(good_auth(), LedgerLauncher(), provider="cursor-cloud", worst_case_cost=2).reservation_id
    failed_before = ledger_bytes(failed_dir)
    failed_stopper = FakeStopper()
    with pytest.raises(limits.ArmObservationError) as exc:
        failed_ledger.observe_arm_limits(reservation_id=failed_rid, elapsed_seconds=1800, stopper=failed_stopper)
    assert exc.value.fields == ("reservation_id",) and exc.value.dispatch is None
    assert not failed_stopper.calls and ledger_bytes(failed_dir) == failed_before

    with pytest.raises(limits.ArmObservationError) as exc:
        failed_ledger.observe_arm_limits(reservation_id=failed_rid, elapsed_seconds=1801, stopper=failed_stopper)
    assert exc.value.fields == ("reservation_id",)
    dispatch = exc.value.dispatch
    assert dispatch is not None and dispatch.stopped and dispatch.persisted
    assert dispatch.shutdown_requested == (peer_rid,)
    assert failed_stopper.calls == [(peer_rid, "cursor-cloud", "arm-1", limits.StopReason.TIMEOUT_EXCEEDED)]
    failed_snap = TrialLedger(failed_dir).snapshot()
    assert failed_snap.stop_requests == (limits.StopRecord(5, limits.StopReason.TIMEOUT_EXCEEDED, None),)
    assert failed_snap.unconfirmed_stops == {peer_rid}
    assert_starts_refused(failed_dir)


def test_unwritable_stop_keeps_status_and_summary_truthful(tmp_path: Path) -> None:
    def fail_write(fd: int, data: bytes) -> None:
        raise OSError(28, "No space left on device")

    zero_dir = tmp_path / "zero-arms"
    TrialLedger(zero_dir)
    zero_result = TrialLedger(zero_dir, write=fail_write).request_stop(limits.StopReason.OPERATOR_CANCELLED)
    assert zero_result.stopped and not zero_result.persisted and zero_result.reasons == ("ledger-write-failed",)
    assert zero_result.unconfirmed_reservations == ()
    zero_snap = TrialLedger(zero_dir).snapshot()
    assert zero_snap.stopped and not zero_snap.stop_requests and not zero_snap.unconfirmed_stops
    assert zero_snap.failed_stop_reasons == (limits.StopReason.OPERATOR_CANCELLED,)
    zero_summary = limits.safe_summary(zero_snap)
    assert zero_summary["stopped"] is True and zero_summary["stop_reasons"] == ["operator_cancelled"]
    assert zero_summary["unconfirmed_stop_count"] == 0 and zero_summary["escalation_required"] is True
    assert TrialLedger(zero_dir).confirm_stop(FakeTerminalObserver({})).reasons == ("ledger-write-failed",)
    assert_starts_refused(zero_dir)

    one_dir = tmp_path / "one-arm"
    rid = TrialLedger(one_dir).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    one_stopper = FakeStopper()
    one_result = TrialLedger(one_dir, write=fail_write).observe_arm_limits(
        reservation_id=rid, elapsed_seconds=1801, stopper=one_stopper,
    )
    assert one_result.stopped and not one_result.persisted and one_result.reasons == ("ledger-write-failed",)
    assert one_result.shutdown_requested == (rid,)
    repeat_within = TrialLedger(one_dir).observe_arm_limits(reservation_id=rid, elapsed_seconds=10, stopper=one_stopper)
    assert repeat_within.stopped and not repeat_within.persisted
    assert repeat_within.reasons == ("ledger-write-failed",)
    assert repeat_within.unconfirmed_reservations == (rid,)
    one_summary = limits.safe_summary(TrialLedger(one_dir).snapshot())
    assert one_summary["stopped"] is True and one_summary["stop_reasons"] == ["timeout_exceeded"]
    assert one_summary["unconfirmed_stop_count"] == 1 and one_summary["escalation_required"] is True

    mid_dir = tmp_path / "mid-loop"
    mid_rid = TrialLedger(mid_dir).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    stop_writes = 0

    def fail_second_stop_write(fd: int, data: bytes) -> None:
        nonlocal stop_writes
        stop_writes += 1
        if stop_writes == 2:
            raise OSError(28, "No space left on device")
        limits._write_all(fd, data)

    mid_result = TrialLedger(mid_dir, write=fail_second_stop_write).observe_arm_limits(
        reservation_id=mid_rid,
        elapsed_seconds=1801,
        result_bytes=limits.MAX_RESULT_BYTES + 1,
        bundle_bytes=limits.MAX_BUNDLE_BYTES + 1,
        stopper=FakeStopper(),
    )
    assert mid_result.stopped and not mid_result.persisted and mid_result.reasons == ("ledger-write-failed",)
    mid_snap = TrialLedger(mid_dir).snapshot()
    assert [r.reason for r in mid_snap.stop_requests] == [limits.StopReason.TIMEOUT_EXCEEDED]
    assert mid_snap.failed_stop_reasons == (
        limits.StopReason.RESULT_LIMIT_EXCEEDED,
        limits.StopReason.BUNDLE_LIMIT_EXCEEDED,
    )
    mid_summary = limits.safe_summary(mid_snap)
    assert mid_summary["stop_reasons"] == ["timeout_exceeded", "result_limit_exceeded", "bundle_limit_exceeded"]
    assert mid_summary["escalation_required"] is True
    mid_within = TrialLedger(mid_dir).observe_arm_limits(reservation_id=mid_rid, elapsed_seconds=10)
    assert mid_within.stopped and not mid_within.persisted and mid_within.reasons == ("ledger-write-failed",)

    ro_dir = tmp_path / "unwritable-dir"
    ro_rid = TrialLedger(ro_dir).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    broken = TrialLedger(ro_dir, write=fail_write)
    ro_stopper = FakeStopper()
    ro_dir.chmod(0o500)
    try:
        ro_result = broken.observe_arm_limits(reservation_id=ro_rid, elapsed_seconds=1801, stopper=ro_stopper)
        assert ro_result.stopped and not ro_result.persisted
        assert ro_result.reasons == ("ledger-write-failed", "stop-marker-write-failed")
        assert ro_result.shutdown_requested == (ro_rid,)
        in_proc_snap = broken.snapshot()
        assert in_proc_snap.stopped and in_proc_snap.failed_stop_reasons == (limits.StopReason.TIMEOUT_EXCEEDED,)
        assert in_proc_snap.unconfirmed_stops == {ro_rid}
        in_proc_summary = limits.safe_summary(in_proc_snap)
        assert in_proc_summary["stopped"] is True and in_proc_summary["stop_reasons"] == ["timeout_exceeded"]
        assert in_proc_summary["escalation_required"] is True
        assert broken.reserve(good_auth(), provider="cursor-cloud", worst_case_cost=1).reasons == ("trial-stopped",)
        in_proc_within = broken.observe_arm_limits(reservation_id=ro_rid, elapsed_seconds=10)
        assert in_proc_within.stopped and not in_proc_within.persisted
        assert in_proc_within.reasons == ("ledger-write-failed",)
    finally:
        ro_dir.chmod(0o700)

    reopened_ro = TrialLedger(ro_dir).snapshot()
    assert not reopened_ro.stopped and not reopened_ro.failed_stop_reasons
    assert reopened_ro.reservations[ro_rid].status is ReservationStatus.STARTED


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_unreadable_stop_marker_state_is_uncertain_and_refuses_peer_launch(
    tmp_path: Path, provider: str,
) -> None:
    writes = 0

    def fail_outcome_write(fd: int, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        limits._write_all(fd, data)

    def fail_stop_write(fd: int, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    launch_result = TrialLedger(tmp_path, write=fail_outcome_write).launch(
        good_auth(), LedgerLauncher(), provider=provider, worst_case_cost=2,
    )
    rid = launch_result.reservation_id
    assert launch_result.allowed and rid and launch_result.reasons == ("ledger-outcome-unrecorded",)

    stopper = FakeStopper()
    dispatch = TrialLedger(tmp_path, write=fail_stop_write).observe_arm_limits(
        reservation_id=rid, elapsed_seconds=99999, stopper=stopper,
    )
    assert dispatch.stopped and not dispatch.persisted and dispatch.reasons == ("ledger-write-failed",)
    assert stopper.calls == [(rid, provider, None, limits.StopReason.TIMEOUT_EXCEEDED)]

    reopened = TrialLedger(tmp_path)
    readable_snap = reopened.snapshot()
    assert readable_snap.start_refusal == ("trial-stopped",)
    assert readable_snap.unconfirmed_stops == {rid}

    other_provider = "cursor-cloud" if provider == "claude-cloud" else "claude-cloud"
    peer_launcher = LedgerLauncher()
    with patch("os.listdir", side_effect=OSError(errno.EIO, "listing failed")):
        unreadable_snap = reopened.snapshot()
        assert unreadable_snap.integrity_uncertain
        assert "stop-marker-unreadable" in unreadable_snap.integrity_reasons
        assert unreadable_snap.start_refusal == ("ledger-integrity-uncertain",)
        summary = limits.safe_summary(unreadable_snap)
        assert summary["integrity_uncertain"] is True and summary["escalation_required"] is True

        peer_decision = reopened.launch(good_auth(), peer_launcher, provider=other_provider, worst_case_cost=1)
        assert not peer_decision.allowed and peer_decision.reasons == ("ledger-integrity-uncertain",)
        assert not peer_launcher.calls

        confirm_result = reopened.confirm_stop(FakeTerminalObserver({rid: True}))
        assert not confirm_result.confirmed and "stop-marker-unreadable" in confirm_result.reasons

    recovered_snap = reopened.snapshot()
    assert not recovered_snap.integrity_uncertain
    assert recovered_snap.start_refusal == ("trial-stopped",)
    assert recovered_snap.unconfirmed_stops == {rid}
    assert reopened.launch(good_auth(), peer_launcher, provider=other_provider, worst_case_cost=1).reasons == ("trial-stopped",)
    assert not peer_launcher.calls


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_failed_late_arm_discovery_stays_unresolved_and_stops_on_overrun(
    tmp_path: Path, provider: str,
) -> None:
    reason = limits.StopReason.OPERATOR_CANCELLED
    cancel_stopper = FakeStopper()

    def cancel_and_confirm(_provider: str) -> None:
        other = TrialLedger(tmp_path)
        (pending_rid,) = other.request_stop(reason, stopper=cancel_stopper).unconfirmed_reservations
        assert other.confirm_stop(FakeTerminalObserver({pending_rid: True})).confirmed == (pending_rid,)

    writes = 0

    def fail_late_discovery(fd: int, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        limits._write_all(fd, data)

    class FailKnownArmStopper:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str | None, limits.StopReason]] = []

        def request_stop(self, reservation_id: str, prov: str, arm_id: str | None, stop_reason: limits.StopReason) -> None:
            self.calls.append((reservation_id, prov, arm_id, stop_reason))
            if arm_id is not None:
                raise RuntimeError("stop failed for returned arm")

    launch_stopper = FailKnownArmStopper()
    launch_result = TrialLedger(tmp_path, write=fail_late_discovery).launch(
        good_auth(), LedgerLauncher(on_launch=cancel_and_confirm), provider=provider, worst_case_cost=1, stopper=launch_stopper,
    )
    rid = launch_result.reservation_id
    assert not launch_result.allowed and rid
    assert launch_result.reasons == ("trial-stopped-during-launch", "ledger-outcome-unrecorded", "shutdown-request-failed")
    assert launch_stopper.calls == [(rid, provider, "arm-1", reason)]

    reopened = TrialLedger(tmp_path)
    before_overrun = reopened.snapshot()
    assert before_overrun.unconfirmed_stops == {rid}
    assert before_overrun.reservations[rid].status is ReservationStatus.RESERVED
    assert before_overrun.reservations[rid].arm_id is None
    assert limits.safe_summary(before_overrun)["unconfirmed_stop_count"] == 1
    assert limits.safe_summary(before_overrun)["escalation_required"] is True
    assert not reopened.confirm_stop(FakeTerminalObserver({rid: True})).confirmed

    working_stopper = FakeStopper()
    overrun = reopened.observe_arm_limits(reservation_id=rid, elapsed_seconds=99999, stopper=working_stopper)
    assert overrun.stopped and overrun.persisted and overrun.reasons == ()
    assert overrun.shutdown_requested == (rid,) and not overrun.shutdown_errors
    assert overrun.unconfirmed_reservations == (rid,)
    assert working_stopper.calls == [(rid, provider, None, limits.StopReason.TIMEOUT_EXCEEDED)]

    after_reopen = TrialLedger(tmp_path).snapshot()
    assert after_reopen.unconfirmed_stops == {rid}
    assert after_reopen.reservations[rid].status is ReservationStatus.RESERVED
    assert after_reopen.reservations[rid].arm_id is None
    after_summary = limits.safe_summary(after_reopen)
    assert after_summary["unconfirmed_stop_count"] == 1 and after_summary["escalation_required"] is True
    assert_starts_refused(tmp_path)

    assert not TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({rid: False})).confirmed
    fresh_observer = FakeTerminalObserver({rid: True})
    confirmed = TrialLedger(tmp_path).confirm_stop(fresh_observer)
    assert confirmed.confirmed == (rid,) and confirmed.unconfirmed == ()
    assert fresh_observer.calls == [(rid, provider, None)]
    assert not TrialLedger(tmp_path).snapshot().unconfirmed_stops


def test_confirmed_pending_reservation_overrun_without_marker_still_requires_fresh_confirmation(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider="claude-cloud", worst_case_cost=1).reservation_id
    ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    assert ledger.confirm_stop(FakeTerminalObserver({rid: True})).confirmed == (rid,)
    assert not TrialLedger(tmp_path).snapshot().unconfirmed_stops

    stopper = FakeStopper()
    overrun = TrialLedger(tmp_path).observe_arm_limits(reservation_id=rid, elapsed_seconds=99999, stopper=stopper)
    assert overrun.stopped and overrun.persisted and overrun.shutdown_requested == (rid,)
    assert overrun.unconfirmed_reservations == (rid,)
    assert stopper.calls == [(rid, "claude-cloud", None, limits.StopReason.TIMEOUT_EXCEEDED)]
    reopened = TrialLedger(tmp_path).snapshot()
    assert reopened.unconfirmed_stops == {rid}
    assert limits.safe_summary(reopened)["escalation_required"] is True


def test_file_only_sync_failure_preserves_unpersisted_status_and_escalation(tmp_path: Path) -> None:
    def fail_file_sync(fd: int) -> None:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("sync failed")
        os.fsync(fd)

    started_dir = tmp_path / "started"
    rid = TrialLedger(started_dir).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    stopper = FakeStopper()
    failing = TrialLedger(started_dir, sync=fail_file_sync)
    dispatch = failing.observe_arm_limits(reservation_id=rid, elapsed_seconds=1801, stopper=stopper)
    assert dispatch.stopped and not dispatch.persisted and dispatch.reasons == ("ledger-write-failed",)
    assert dispatch.shutdown_requested == (rid,)

    for observer_ledger in (failing, TrialLedger(started_dir)):
        within = observer_ledger.observe_arm_limits(reservation_id=rid, elapsed_seconds=1)
        assert within.stopped and not within.persisted and within.reasons == ("ledger-write-failed",)
        assert within.unconfirmed_reservations == (rid,)
        summary = limits.safe_summary(observer_ledger.snapshot())
        assert summary["stopped"] is True and summary["stop_reasons"] == ["timeout_exceeded"]
        assert summary["unconfirmed_stop_count"] == 1 and summary["escalation_required"] is True
        confirm = observer_ledger.confirm_stop(FakeTerminalObserver({rid: True}))
        assert not confirm.confirmed and confirm.unconfirmed == (rid,) and confirm.reasons == ("ledger-write-failed",)

    zero_dir = tmp_path / "zero-arms"
    TrialLedger(zero_dir)
    zero_failing = TrialLedger(zero_dir, sync=fail_file_sync)
    zero_dispatch = zero_failing.request_stop(limits.StopReason.OPERATOR_CANCELLED)
    assert zero_dispatch.stopped and not zero_dispatch.persisted and zero_dispatch.reasons == ("ledger-write-failed",)
    for observer_ledger in (zero_failing, TrialLedger(zero_dir)):
        snap = observer_ledger.snapshot()
        assert snap.failed_stop_reasons == (limits.StopReason.OPERATOR_CANCELLED,)
        summary = limits.safe_summary(snap)
        assert summary["stopped"] is True and summary["stop_reasons"] == ["operator_cancelled"]
        assert summary["unconfirmed_stop_count"] == 0 and summary["escalation_required"] is True
        assert observer_ledger.confirm_stop(FakeTerminalObserver({})).reasons == ("ledger-write-failed",)
    assert_starts_refused(zero_dir)

    durable_dir = tmp_path / "durable"
    durable_ledger = TrialLedger(durable_dir)
    durable_rid = durable_ledger.launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=2).reservation_id
    durable_dispatch = durable_ledger.observe_arm_limits(reservation_id=durable_rid, elapsed_seconds=1801, stopper=FakeStopper())
    assert durable_dispatch.stopped and durable_dispatch.persisted and durable_dispatch.reasons == ()
    for observer_ledger in (durable_ledger, TrialLedger(durable_dir)):
        within = observer_ledger.observe_arm_limits(reservation_id=durable_rid, elapsed_seconds=1)
        assert within.stopped and within.persisted and within.reasons == ()
    assert TrialLedger(durable_dir).confirm_stop(FakeTerminalObserver({durable_rid: True})).confirmed == (durable_rid,)
    assert not limits.safe_summary(TrialLedger(durable_dir).snapshot())["escalation_required"]


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_delayed_confirmation_predating_new_stop_is_rejected(tmp_path: Path, provider: str) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider=provider, worst_case_cost=2).reservation_id
    ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    working_stopper = FakeStopper()

    def fail_write(fd: int, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    class FailingStopper:
        def request_stop(self, reservation_id: str, prov: str, arm_id: str | None, reason: limits.StopReason) -> None:
            raise RuntimeError("shutdown failed")

    class DelayedPendingObserver:
        def confirm_stopped(self, reservation_id: str, prov: str, arm_id: str | None) -> bool:
            assert (reservation_id, prov, arm_id) == (rid, provider, None)
            assert TrialLedger(tmp_path).confirm_stop(FakeTerminalObserver({rid: True})).confirmed == (rid,)
            assert not TrialLedger(tmp_path, write=fail_write).record_started(
                rid, "late-arm", stopper=FailingStopper(),
            )
            overrun = TrialLedger(tmp_path).observe_arm_limits(
                reservation_id=rid, elapsed_seconds=99999, stopper=working_stopper,
            )
            assert overrun.stopped and overrun.persisted
            assert overrun.shutdown_requested == (rid,) and overrun.unconfirmed_reservations == (rid,)
            return True

    stale_result = ledger.confirm_stop(DelayedPendingObserver())
    assert stale_result.confirmed == () and stale_result.unconfirmed == (rid,)
    assert working_stopper.calls == [(rid, provider, None, limits.StopReason.TIMEOUT_EXCEEDED)]

    reopened = TrialLedger(tmp_path).snapshot()
    assert reopened.unconfirmed_stops == {rid}
    assert reopened.reservations[rid].status is ReservationStatus.RESERVED and reopened.reservations[rid].arm_id is None
    summary = limits.safe_summary(reopened)
    assert summary["unconfirmed_stop_count"] == 1 and summary["escalation_required"] is True
    assert_starts_refused(tmp_path)

    fresh_observer = FakeTerminalObserver({rid: True})
    fresh_result = TrialLedger(tmp_path).confirm_stop(fresh_observer)
    assert fresh_result.confirmed == (rid,) and fresh_result.unconfirmed == ()
    assert fresh_observer.calls == [(rid, provider, None)]
    final = TrialLedger(tmp_path).snapshot()
    assert not final.unconfirmed_stops and not limits.safe_summary(final)["escalation_required"]

    started_dir = tmp_path / "started"
    started_ledger = TrialLedger(started_dir)
    started_rid = started_ledger.launch(good_auth(), LedgerLauncher(), provider=provider, worst_case_cost=2).reservation_id
    started_ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())

    class DelayedStartedObserver:
        def confirm_stopped(self, reservation_id: str, prov: str, arm_id: str | None) -> bool:
            TrialLedger(started_dir).observe_arm_limits(
                reservation_id=started_rid, elapsed_seconds=99999, stopper=FakeStopper(),
            )
            return True

    started_stale = started_ledger.confirm_stop(DelayedStartedObserver())
    assert started_stale.confirmed == () and started_stale.unconfirmed == (started_rid,)
    assert TrialLedger(started_dir).snapshot().unconfirmed_stops == {started_rid}
    assert TrialLedger(started_dir).confirm_stop(FakeTerminalObserver({started_rid: True})).confirmed == (started_rid,)


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_stop_dispatches_shutdown_when_reread_fails_after_stop_write_failure(
    tmp_path: Path, provider: str,
) -> None:
    writes = 0

    def fail_second_write(fd: int, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError(errno.EIO, "outcome write failed")
        limits._write_all(fd, data)

    launch_result = TrialLedger(tmp_path, write=fail_second_write).launch(
        good_auth(), LedgerLauncher(), provider=provider, worst_case_cost=2,
    )
    rid = launch_result.reservation_id
    assert launch_result.allowed and rid and launch_result.reasons == ("ledger-outcome-unrecorded",)

    real_pread = os.pread
    fail_pread = False

    def fail_stop_write(fd: int, data: bytes) -> None:
        nonlocal fail_pread
        fail_pread = True
        raise OSError(errno.EIO, "stop write failed")

    def pread_after_write(fd: int, n: int, offset: int) -> bytes:
        if fail_pread:
            raise OSError(errno.EIO, "reread failed")
        return real_pread(fd, n, offset)

    stopper = FakeStopper()
    with patch("os.pread", side_effect=pread_after_write):
        dispatch = TrialLedger(tmp_path, write=fail_stop_write).observe_arm_limits(
            reservation_id=rid, elapsed_seconds=99999, stopper=stopper,
        )
    assert dispatch.stopped and not dispatch.persisted and dispatch.reasons == ("ledger-write-failed",)
    assert dispatch.shutdown_requested == (rid,) and not dispatch.shutdown_errors
    assert dispatch.unconfirmed_reservations == (rid,)
    assert stopper.calls == [(rid, provider, None, limits.StopReason.TIMEOUT_EXCEEDED)]

    reopened = TrialLedger(tmp_path).snapshot()
    assert reopened.stopped and reopened.unconfirmed_stops == {rid}
    assert reopened.failed_stop_reasons == (limits.StopReason.TIMEOUT_EXCEEDED,)
    assert limits.safe_summary(reopened)["escalation_required"] is True
    assert_starts_refused(tmp_path)

    confirmed_dir = tmp_path / "confirmed-pending"
    confirmed_ledger = TrialLedger(confirmed_dir)
    confirmed_rid = confirmed_ledger.reserve(good_auth(), provider=provider, worst_case_cost=2).reservation_id
    confirmed_ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    assert confirmed_ledger.confirm_stop(FakeTerminalObserver({confirmed_rid: True})).confirmed == (confirmed_rid,)

    fail_pread = False
    confirmed_stopper = FakeStopper()
    with patch("os.pread", side_effect=pread_after_write):
        confirmed_dispatch = TrialLedger(confirmed_dir, write=fail_stop_write).observe_arm_limits(
            reservation_id=confirmed_rid, elapsed_seconds=99999, stopper=confirmed_stopper,
        )
    assert confirmed_dispatch.stopped and not confirmed_dispatch.persisted
    assert confirmed_dispatch.shutdown_requested == (confirmed_rid,)
    assert confirmed_dispatch.unconfirmed_reservations == (confirmed_rid,)
    assert confirmed_stopper.calls == [(confirmed_rid, provider, None, limits.StopReason.TIMEOUT_EXCEEDED)]
    assert TrialLedger(confirmed_dir).snapshot().unconfirmed_stops == {confirmed_rid}


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_replay_preserves_late_arm_discovered_after_trigger_stop_invalidates_pending_confirmation(
    tmp_path: Path, provider: str,
) -> None:
    ledger = TrialLedger(tmp_path)
    rid = ledger.reserve(good_auth(), provider=provider, worst_case_cost=2).reservation_id
    ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    assert ledger.confirm_stop(FakeTerminalObserver({rid: True})).confirmed == (rid,)
    ledger.request_stop(limits.StopReason.PROVIDER_OUTAGE, trigger_reservation_id=rid, stopper=FakeStopper())
    with ledger.ledger_path.open("ab") as stream:
        stream.write(_line(
            seq=5,
            event="late_arm_discovered",
            reservation_id=rid,
            provider=provider,
            arm_id="late-real-id",
        ))

    reopened = TrialLedger(tmp_path)
    snap = reopened.snapshot()
    assert not snap.integrity_uncertain and snap.integrity_reasons == ()
    assert snap.reservations[rid] == ReservationRecord(
        rid, provider, Decimal(2), ReservationStatus.STARTED, arm_id="late-real-id",
    )
    assert snap.unconfirmed_stops == {rid}

    stopper = FakeStopper()
    dispatch = reopened.request_stop(limits.StopReason.PROVIDER_OUTAGE, stopper=stopper)
    assert dispatch.persisted and dispatch.shutdown_requested == (rid,)
    assert stopper.calls == [(rid, provider, "late-real-id", limits.StopReason.PROVIDER_OUTAGE)]

    observer = FakeTerminalObserver({rid: True})
    confirmed = reopened.confirm_stop(observer)
    assert confirmed.confirmed == (rid,) and confirmed.unconfirmed == ()
    assert observer.calls == [(rid, provider, "late-real-id")]

    invalid_dir = tmp_path / "no-prior-pending-confirmation"
    invalid_ledger = TrialLedger(invalid_dir)
    invalid_rid = invalid_ledger.reserve(good_auth(), provider=provider, worst_case_cost=2).reservation_id
    invalid_ledger.request_stop(limits.StopReason.PROVIDER_OUTAGE, trigger_reservation_id=invalid_rid)
    with invalid_ledger.ledger_path.open("ab") as stream:
        stream.write(_line(
            seq=3,
            event="late_arm_discovered",
            reservation_id=invalid_rid,
            provider=provider,
            arm_id="late-real-id",
        ))
    invalid_snap = TrialLedger(invalid_dir).snapshot()
    assert invalid_snap.integrity_uncertain and invalid_snap.integrity_reasons == ("record-transition-invalid",)
    assert invalid_snap.reservations[invalid_rid].arm_id is None


NEON = NEON_PAIR.pair_id
NEON_CAPS = {"claude-cloud": 5, "gemini-trial": 5}


def neon_auth(**changes: object) -> PreflightAuthorization:
    auth = PreflightAuthorization(
        target=TrialTarget(REV, DIGEST),
        opt_in=PairOptIn(True, NEON, REV, DIGEST),
        approval=PairBudgetApproval(True, NEON, REV, DIGEST, NEON_CAPS, Decimal("8")),
        meter=MeterObservation(available=True, trustworthy=True),
        stop_capability=PairStopCapability(NEON, frozenset(NEON_PAIR.providers)),
    )
    return dataclasses.replace(auth, **changes)


def neon_approval(**changes: object) -> PairBudgetApproval:
    return dataclasses.replace(neon_auth().approval, **changes)


def test_original_approval_binds_only_original_pair(tmp_path: Path) -> None:
    assert validate_preflight(good_auth(), pair=CLEAN_PAIR).allowed
    for pair_id in (CLEAN_PAIR.pair_id, NEON):
        pair_records = {
            "opt-in-pair-mismatch": good_auth(opt_in=PairOptIn(True, pair_id, REV, DIGEST)),
            "approval-pair-mismatch": good_auth(approval=PairBudgetApproval(True, pair_id, REV, DIGEST, {"claude-cloud": 5, "cursor-cloud": 5}, 8)),
            "stop-capability-pair-mismatch": good_auth(stop_capability=PairStopCapability(pair_id, frozenset(TRIAL_PROVIDERS))),
        }
        for reason, auth in pair_records.items():
            assert validate_preflight(auth).reasons == (reason,)

    refused = validate_preflight(good_auth(), pair=NEON_PAIR)
    assert refused.reasons == ("opt-in-pair-mismatch", "approval-pair-mismatch", "stop-capability-pair-mismatch")
    launcher = LedgerLauncher()
    result = TrialLedger(tmp_path, pair=NEON_PAIR).launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1)
    assert result.reasons == ("preflight-not-allowed",)
    assert launcher.calls == [] and ledger_bytes(tmp_path) == b""


NEON_REJECTED = {
    "opt-in-missing": (neon_auth(opt_in=None), "opt-in-missing"),
    "opt-in-disabled": (neon_auth(opt_in=PairOptIn(False, NEON, REV, DIGEST)), "opt-in-disabled"),
    "opt-in-other-revision": (neon_auth(opt_in=PairOptIn(True, NEON, "c" * 40, DIGEST)), "opt-in-target-mismatch"),
    "opt-in-other-digest": (neon_auth(opt_in=PairOptIn(True, NEON, REV, "sha256:" + "d" * 64)), "opt-in-target-mismatch"),
    "opt-in-clean-id": (neon_auth(opt_in=PairOptIn(True, CLEAN_PAIR.pair_id, REV, DIGEST)), "opt-in-pair-mismatch"),
    "opt-in-other-version": (neon_auth(opt_in=PairOptIn(True, "claude-gemini-neon-clean-v2", REV, DIGEST)), "opt-in-pair-mismatch"),
    "approval-unapproved": (neon_auth(approval=neon_approval(approved=False)), "approval-not-granted"),
    "approval-clean-id": (neon_auth(approval=neon_approval(pair=CLEAN_PAIR.pair_id)), "approval-pair-mismatch"),
    "approval-clean-caps": (neon_auth(approval=neon_approval(provider_caps={"claude-cloud": 5, "cursor-cloud": 5})), "provider-caps-mismatch"),
    "approval-adds-cursor": (neon_auth(approval=neon_approval(provider_caps={**NEON_CAPS, "cursor-cloud": 5})), "provider-caps-mismatch"),
    "approval-no-gemini-cap": (neon_auth(approval=neon_approval(provider_caps={"claude-cloud": 5})), "provider-cap-invalid:gemini-trial"),
    "stop-missing": (neon_auth(stop_capability=None), "stop-capability-missing"),
    "stop-clean-id": (neon_auth(stop_capability=PairStopCapability(CLEAN_PAIR.pair_id, frozenset(NEON_PAIR.providers))), "stop-capability-pair-mismatch"),
    "stop-claude-only": (neon_auth(stop_capability=PairStopCapability(NEON, frozenset({"claude-cloud"}))), "stop-capability-unconfirmed"),
}


@pytest.mark.parametrize(("auth", "reason"), NEON_REJECTED.values(), ids=NEON_REJECTED.keys())
def test_neon_pair_requires_own_opt_in_approval_caps_and_stop(auth: PreflightAuthorization, reason: str) -> None:
    from lib.qa_runners import gemini_trial

    assert NEON_PAIR.providers == ("claude-cloud", gemini_trial.PROVIDER)
    assert validate_preflight(neon_auth(), pair=NEON_PAIR).allowed
    decision = validate_preflight(auth, pair=NEON_PAIR)
    assert not decision.allowed and reason in decision.reasons
    launcher = FakeLauncher()
    for provider in NEON_PAIR.providers:
        assert not guarded_launch(auth, launcher, provider=provider, worst_case_cost=1, pair=NEON_PAIR).allowed
    unregistered = TrialPair("claude-gemini-neon-clean-v2", NEON_PAIR.providers)
    assert validate_preflight(neon_auth(), pair=unregistered).reasons == ("pair-unknown",)
    assert not guarded_launch(neon_auth(), launcher, provider="gemini-trial", worst_case_cost=1, pair=unregistered).allowed
    assert launcher.calls == []


def test_neon_caps_enforced_independently(tmp_path: Path) -> None:
    auth = neon_auth(approval=neon_approval(provider_caps={"claude-cloud": 3, "gemini-trial": 2}, total_cap=4))
    neon = TrialLedger(tmp_path / "neon", pair=NEON_PAIR)
    clean = TrialLedger(tmp_path / "clean")
    launcher = LedgerLauncher()

    assert neon.launch(auth, launcher, provider="gemini-trial", worst_case_cost=3).reasons == ("provider-cap-exceeded",)
    assert neon.launch(auth, launcher, provider="gemini-trial", worst_case_cost=2).allowed
    assert neon.launch(auth, launcher, provider="claude-cloud", worst_case_cost=3).reasons == ("total-cap-exceeded",)
    for provider in TRIAL_PROVIDERS:
        assert clean.launch(good_auth(), launcher, provider=provider, worst_case_cost=4).allowed
    assert launcher.calls == [("gemini-trial", Decimal(2)), ("claude-cloud", Decimal(4)), ("cursor-cloud", Decimal(4))]
    assert neon.snapshot().provider_reserved == {"claude-cloud": Decimal(0), "gemini-trial": Decimal(2)}
    assert clean.snapshot().total_reserved == Decimal(8)


def test_pair_ledger_refuses_third_launch_and_foreign_provider(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path, pair=NEON_PAIR)
    launcher = LedgerLauncher()
    assert ledger.launch(neon_auth(), launcher, provider="cursor-cloud", worst_case_cost=1).reasons == ("provider-unknown",)
    assert launcher.calls == [] and ledger_bytes(tmp_path) == b""

    for provider in NEON_PAIR.providers:
        assert ledger.launch(neon_auth(), launcher, provider=provider, worst_case_cost=1).allowed
    before = ledger_bytes(tmp_path)
    for provider in NEON_PAIR.providers:
        refused = ledger.launch(neon_auth(), launcher, provider=provider, worst_case_cost=1)
        assert refused.reasons == ("provider-limit-reached", "total-limit-reached")
    assert [p for p, _ in launcher.calls] == list(NEON_PAIR.providers)
    assert ledger_bytes(tmp_path) == before
    assert limits.safe_summary(ledger.snapshot())["attempts"] == {"total": "2/2", "claude-cloud": "1/1", "gemini-trial": "1/1", "failed_starts": 0}

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / LEDGER_FILE).write_bytes(_line(pair=NEON, seq=1, event="reserve", reservation_id="r1", provider="cursor-cloud", worst_case_cost="1", revision=REV, manifest_digest=DIGEST))
    snap = TrialLedger(foreign, pair=NEON_PAIR).snapshot()
    assert snap.integrity_reasons == ("record-fields-invalid",) and snap.reservations == {}


def _neon_written(path: Path) -> None:
    assert TrialLedger(path, pair=NEON_PAIR).launch(neon_auth(), LedgerLauncher(), provider="gemini-trial", worst_case_cost=1).allowed


def _clean_written(path: Path) -> None:
    assert TrialLedger(path).launch(good_auth(), LedgerLauncher(), provider="claude-cloud", worst_case_cost=1).allowed


def _neon_with_line(entry: dict) -> object:
    def write(path: Path) -> None:
        _neon_written(path)
        with open(path / LEDGER_FILE, "ab") as f:
            f.write(_line(**entry))
    return write


REPLAYS = {
    "neon-opened-as-clean": (_neon_written, CLEAN_PAIR, good_auth()),
    "clean-opened-as-neon": (_clean_written, NEON_PAIR, neon_auth()),
    "neon-v2-tag": (_neon_with_line({"pair": "claude-gemini-neon-clean-v2", "seq": 3, "event": "stop_requested", "reason": "operator_cancelled"}), NEON_PAIR, neon_auth()),
    "neon-untagged-stop": (_neon_with_line({"seq": 3, "event": "stop_requested", "reason": "operator_cancelled"}), NEON_PAIR, neon_auth()),
}


@pytest.mark.parametrize(("write", "pair", "auth"), REPLAYS.values(), ids=REPLAYS.keys())
def test_ledger_replay_refuses_other_pair_authority(tmp_path: Path, write, pair: TrialPair, auth: PreflightAuthorization) -> None:
    write(tmp_path)
    before = ledger_bytes(tmp_path)
    ledger = TrialLedger(tmp_path, pair=pair)
    snap = ledger.snapshot()
    assert snap.integrity_uncertain and snap.integrity_reasons == ("record-pair-mismatch",)
    launcher = LedgerLauncher()
    for provider in pair.providers:
        assert ledger.launch(auth, launcher, provider=provider, worst_case_cost=1).reasons == ("ledger-integrity-uncertain",)
    assert launcher.calls == [] and ledger_bytes(tmp_path) == before


FOREIGN_STOPS = {
    "clean-stops-neon": (_neon_written, NEON_PAIR, CLEAN_PAIR, neon_auth(), "claude-cloud"),
    "neon-stops-clean": (_clean_written, CLEAN_PAIR, NEON_PAIR, good_auth(), "cursor-cloud"),
}


@pytest.mark.parametrize(("write", "owner", "other", "auth", "second"), FOREIGN_STOPS.values(), ids=FOREIGN_STOPS.keys())
def test_stop_from_other_pair_leaves_foreign_ledger_untouched(
    tmp_path: Path, write, owner: TrialPair, other: TrialPair, auth: PreflightAuthorization, second: str,
) -> None:
    write(tmp_path)
    before = (ledger_bytes(tmp_path), sorted(os.listdir(tmp_path)))
    result = TrialLedger(tmp_path, pair=other).request_stop(limits.StopReason.OPERATOR_CANCELLED, stopper=FakeStopper())
    assert result.persisted is False and result.reasons == ("record-pair-mismatch",)
    assert (ledger_bytes(tmp_path), sorted(os.listdir(tmp_path))) == before
    owned = TrialLedger(tmp_path, pair=owner)
    snap = owned.snapshot()
    assert not snap.stopped and not snap.integrity_uncertain and snap.failed_stop_reasons == ()
    assert owned.launch(auth, LedgerLauncher(), provider=second, worst_case_cost=1).allowed


def test_stop_on_own_ledger_with_later_pair_mismatch_still_marks_failed(tmp_path: Path) -> None:
    _neon_with_line({"pair": "claude-gemini-neon-clean-v2", "seq": 3, "event": "stop_requested", "reason": "operator_cancelled"})(tmp_path)
    result = TrialLedger(tmp_path, pair=NEON_PAIR).request_stop(limits.StopReason.OPERATOR_CANCELLED)
    assert result.persisted is False and result.reasons == ("record-pair-mismatch",)
    assert (tmp_path / "stop-failed-operator_cancelled").exists()
    assert TrialLedger(tmp_path, pair=NEON_PAIR).snapshot().failed_stop_reasons == (limits.StopReason.OPERATOR_CANCELLED,)


GOLDEN_CLEAN_LEDGER = b"".join(
    line.encode() + b"\n"
    for line in (
        '{"schema":1,"seq":1,"event":"reserve","reservation_id":"00000000000000000000000000000001","provider":"claude-cloud","worst_case_cost":"3","revision":"' + REV + '","manifest_digest":"' + DIGEST + '"}',
        '{"schema":1,"seq":2,"event":"launch_started","reservation_id":"00000000000000000000000000000001","provider":"claude-cloud","arm_id":"arm-1"}',
        '{"schema":1,"seq":3,"event":"reserve","reservation_id":"00000000000000000000000000000002","provider":"cursor-cloud","worst_case_cost":"2","revision":"' + REV + '","manifest_digest":"' + DIGEST + '"}',
        '{"schema":1,"seq":4,"event":"launch_failed","reservation_id":"00000000000000000000000000000002","provider":"cursor-cloud","error_type":"RuntimeError"}',
        '{"schema":1,"seq":5,"event":"stop_requested","reason":"operator_cancelled"}',
        '{"schema":1,"seq":6,"event":"stop_confirmed","reservation_id":"00000000000000000000000000000001","provider":"claude-cloud","arm_id":"arm-1"}',
    )
)


def test_original_ledger_entries_unchanged(tmp_path: Path) -> None:
    ids = iter([uuid.UUID(int=1), uuid.UUID(int=2)])
    with patch.object(limits.uuid, "uuid4", lambda: next(ids)):
        ledger = TrialLedger(tmp_path)
        launcher = LedgerLauncher()
        started = ledger.launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=3)
        launcher.result = RuntimeError("boom")
        ledger.launch(good_auth(), launcher, provider="cursor-cloud", worst_case_cost=2)
        ledger.request_stop(limits.StopReason.OPERATOR_CANCELLED)
        assert ledger.confirm_stop(FakeTerminalObserver({started.reservation_id: True})).confirmed == (started.reservation_id,)

    assert ledger_bytes(tmp_path) == GOLDEN_CLEAN_LEDGER
    assert limits.safe_summary(ledger.snapshot()) == {
        "revision": REV,
        "manifest_digest": DIGEST,
        "attempts": {"total": "2/2", "claude-cloud": "1/1", "cursor-cloud": "1/1", "failed_starts": 1},
        "spend": {"reserved_worst_case": {"total": "5", "claude-cloud": "3", "cursor-cloud": "2"}, "measured": "unknown"},
        "limits": {"timeout_seconds": 1800, "result_bytes": 1048576, "bundle_bytes": 524288000},
        "stopped": True,
        "stop_reasons": ["operator_cancelled"],
        "unconfirmed_stop_count": 0,
        "integrity_uncertain": False,
        "escalation_required": False,
    }
