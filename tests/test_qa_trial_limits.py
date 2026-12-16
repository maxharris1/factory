from __future__ import annotations

import ast
import dataclasses
import json
import os
import stat
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from lib import qa_trial_limits as limits
from lib.qa_trial_limits import (
    LEDGER_FILE,
    LOCK_FILE,
    TRIAL_PROVIDERS,
    BudgetApproval,
    LedgerPathError,
    LedgerSnapshot,
    MeterObservation,
    OperatorOptIn,
    PreflightAuthorization,
    ReservationRecord,
    ReservationStatus,
    StopCapability,
    TrialLedger,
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


def test_interrupted_reservation_write_launches_nothing_and_halts_the_ledger(tmp_path: Path) -> None:
    def partial_write(fd: int, data: bytes) -> None:
        os.write(fd, data[: len(data) // 2])
        raise OSError(28, "No space left on device")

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
    "unknown-event": _line(seq=2, event="stop_requested", reservation_id="r", provider="claude-cloud"),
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
