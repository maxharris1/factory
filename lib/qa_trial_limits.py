"""Fail-closed launch gates for a manual QA provider trial (docs/architecture/qa-provider-trial.md)."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException, Inexact, Rounded, localcontext
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from lib.qa_storage import BUNDLE_CAP, RESULT_CAP

TRIAL_PROVIDERS: tuple[str, str] = ("claude-cloud", "cursor-cloud")
MAX_ATTEMPTS_PER_PROVIDER = 1
MAX_TOTAL_ATTEMPTS = 2
MAX_ARM_TIMEOUT_SECONDS = 1800
MAX_RESULT_BYTES = RESULT_CAP
MAX_BUNDLE_BYTES = BUNDLE_CAP


@dataclass(frozen=True)
class TrialTarget:
    revision: str
    manifest_digest: str


@dataclass(frozen=True)
class OperatorOptIn:
    enabled: bool
    revision: str
    manifest_digest: str


@dataclass(frozen=True)
class BudgetApproval:
    approved: bool
    revision: str
    manifest_digest: str
    provider_caps: Mapping[str, object]
    total_cap: object

    def __post_init__(self) -> None:
        if isinstance(self.provider_caps, Mapping):
            object.__setattr__(self, "provider_caps", MappingProxyType(dict(self.provider_caps)))


@dataclass(frozen=True)
class MeterObservation:
    available: bool
    trustworthy: bool


@dataclass(frozen=True)
class StopCapability:
    confirmed_providers: frozenset[str]

    def __post_init__(self) -> None:
        confirmed = self.confirmed_providers
        if isinstance(confirmed, (set, frozenset, list, tuple)) and all(isinstance(p, str) for p in confirmed):
            object.__setattr__(self, "confirmed_providers", frozenset(confirmed))


@dataclass(frozen=True)
class PreflightAuthorization:
    target: TrialTarget | None
    opt_in: OperatorOptIn | None
    approval: BudgetApproval | None
    meter: MeterObservation | None
    stop_capability: StopCapability | None


@dataclass(frozen=True)
class ValidatedBudget:
    provider_caps: Mapping[str, Decimal]
    total_cap: Decimal


@dataclass(frozen=True)
class PreflightDecision:
    allowed: bool
    reasons: tuple[str, ...]
    budget: ValidatedBudget | None = None


@dataclass(frozen=True)
class LaunchBudgetDecision:
    allowed: bool
    reasons: tuple[str, ...]
    worst_case_cost: Decimal | None = None
    arm_id: str | None = None
    reservation_id: str | None = None


class TrialLauncher(Protocol):
    def launch(self, provider: str, worst_case_cost: Decimal) -> str: ...


class MeterProbe(Protocol):
    def observe(self) -> MeterObservation: ...


def _parse_amount(value: object, label: str, *, allow_zero: bool) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{label} must be a number")
    amount = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not amount.is_finite():
        raise ValueError(f"{label} must be finite")
    if amount < 0 or (amount == 0 and not allow_zero):
        raise ValueError(f"{label} is out of range")
    return amount


def parse_positive_amount(value: object, *, label: str = "amount") -> Decimal:
    return _parse_amount(value, label, allow_zero=False)


def parse_non_negative_amount(value: object, *, label: str = "amount") -> Decimal:
    return _parse_amount(value, label, allow_zero=True)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _matches_target(record: OperatorOptIn | BudgetApproval, target: TrialTarget) -> bool:
    return record.revision == target.revision and record.manifest_digest == target.manifest_digest


def _validate_budget(approval: BudgetApproval) -> tuple[ValidatedBudget | None, list[str]]:
    caps = approval.provider_caps
    if not isinstance(caps, Mapping):
        return None, ["provider-caps-invalid"]
    reasons = []
    if set(caps) != set(TRIAL_PROVIDERS):
        reasons.append("provider-caps-mismatch")
    parsed = {}
    for provider in TRIAL_PROVIDERS:
        try:
            parsed[provider] = parse_positive_amount(caps.get(provider), label=f"{provider} cap")
        except ValueError:
            reasons.append(f"provider-cap-invalid:{provider}")
    try:
        total = parse_positive_amount(approval.total_cap, label="total cap")
    except ValueError:
        reasons.append("total-cap-invalid")
    if reasons:
        return None, reasons
    return ValidatedBudget(MappingProxyType(parsed), total), []


def _stop_confirmed(stop: StopCapability) -> bool:
    confirmed = stop.confirmed_providers
    return isinstance(confirmed, frozenset) and all(isinstance(p, str) for p in confirmed) and set(TRIAL_PROVIDERS) <= confirmed


def validate_preflight(auth: PreflightAuthorization | None) -> PreflightDecision:
    if auth is None:
        return PreflightDecision(False, ("authorization-missing",))
    target = auth.target
    if target is None or not (_identifier(target.revision) and _identifier(target.manifest_digest)):
        return PreflightDecision(False, ("target-invalid",))

    reasons: list[str] = []
    opt_in = auth.opt_in
    if opt_in is None:
        reasons.append("opt-in-missing")
    elif opt_in.enabled is not True:
        reasons.append("opt-in-disabled")
    elif not _matches_target(opt_in, target):
        reasons.append("opt-in-target-mismatch")

    budget = None
    approval = auth.approval
    if approval is None:
        reasons.append("approval-missing")
    elif approval.approved is not True:
        reasons.append("approval-not-granted")
    elif not _matches_target(approval, target):
        reasons.append("approval-target-mismatch")
    else:
        budget, budget_reasons = _validate_budget(approval)
        reasons.extend(budget_reasons)

    meter = auth.meter
    if not isinstance(meter, MeterObservation):
        reasons.append("meter-missing")
    elif meter.available is not True:
        reasons.append("meter-unavailable")
    elif meter.trustworthy is not True:
        reasons.append("meter-untrustworthy")

    stop = auth.stop_capability
    if stop is None:
        reasons.append("stop-capability-missing")
    elif not _stop_confirmed(stop):
        reasons.append("stop-capability-unconfirmed")

    if reasons:
        return PreflightDecision(False, tuple(reasons))
    return PreflightDecision(True, (), budget)


def _exact_add(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as exact:
        exact.prec = 100
        exact.traps[Inexact] = exact.traps[Rounded] = True
        return a + b


def check_launch_budget(
    decision: PreflightDecision,
    *,
    provider: str,
    worst_case_cost: object,
    provider_reserved: object = Decimal(0),
    total_reserved: object = Decimal(0),
) -> LaunchBudgetDecision:
    budget = decision.budget
    if not decision.allowed or budget is None:
        return LaunchBudgetDecision(False, ("preflight-not-allowed",))
    if provider not in TRIAL_PROVIDERS:
        return LaunchBudgetDecision(False, ("provider-unknown",))
    try:
        cost = parse_positive_amount(worst_case_cost, label="worst-case cost")
        provider_spent = parse_non_negative_amount(provider_reserved, label="provider reserved")
        total_spent = parse_non_negative_amount(total_reserved, label="total reserved")
    except ValueError:
        return LaunchBudgetDecision(False, ("amount-invalid",))

    reasons = []
    try:
        provider_total = _exact_add(provider_spent, cost)
        grand_total = _exact_add(total_spent, cost)
    except DecimalException:
        return LaunchBudgetDecision(False, ("amount-invalid",))
    if provider_total > budget.provider_caps[provider]:
        reasons.append("provider-cap-exceeded")
    if grand_total > budget.total_cap:
        reasons.append("total-cap-exceeded")
    if reasons:
        return LaunchBudgetDecision(False, tuple(reasons), cost)
    return LaunchBudgetDecision(True, (), cost)


def _probe(meter_probe: MeterProbe) -> MeterObservation | None:
    try:
        observation = meter_probe.observe()
    except Exception:
        return None
    return observation if isinstance(observation, MeterObservation) else None


def _with_fresh_meter(auth: PreflightAuthorization | None, meter_probe: MeterProbe | None) -> PreflightAuthorization | None:
    if meter_probe is None or auth is None:
        return auth
    return PreflightAuthorization(auth.target, auth.opt_in, auth.approval, _probe(meter_probe), auth.stop_capability)


def guarded_launch(
    auth: PreflightAuthorization | None,
    launcher: TrialLauncher,
    *,
    provider: str,
    worst_case_cost: object,
    provider_reserved: object = Decimal(0),
    total_reserved: object = Decimal(0),
    meter_probe: MeterProbe | None = None,
) -> LaunchBudgetDecision:
    decision = check_launch_budget(
        validate_preflight(_with_fresh_meter(auth, meter_probe)),
        provider=provider,
        worst_case_cost=worst_case_cost,
        provider_reserved=provider_reserved,
        total_reserved=total_reserved,
    )
    if not decision.allowed:
        return decision
    arm_id = launcher.launch(provider, decision.worst_case_cost)
    return LaunchBudgetDecision(True, (), decision.worst_case_cost, arm_id)


LEDGER_FILE = "trial-ledger.jsonl"
LOCK_FILE = "trial-ledger.lock"
LEDGER_SCHEMA = 1


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    STARTED = "started"
    FAILED = "failed"


@dataclass(frozen=True)
class ReservationRecord:
    reservation_id: str
    provider: str
    worst_case_cost: Decimal
    status: ReservationStatus
    arm_id: str | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class LedgerSnapshot:
    target: TrialTarget | None = None
    reservations: Mapping[str, ReservationRecord] = field(default_factory=dict)
    provider_attempts: Mapping[str, int] = field(default_factory=dict)
    total_attempts: int = 0
    provider_reserved: Mapping[str, Decimal] = field(default_factory=dict)
    total_reserved: Decimal = Decimal(0)
    next_seq: int = 1
    integrity_uncertain: bool = False
    integrity_reasons: tuple[str, ...] = ()


class LedgerPathError(ValueError):
    pass


class _LedgerCorrupt(Exception):
    pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _no_constants(name: str) -> object:
    raise _LedgerCorrupt("non-finite-number")


def _same_or_inside(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


class _Replay:
    def __init__(self) -> None:
        self.target: TrialTarget | None = None
        self.records: dict[str, ReservationRecord] = {}
        self.provider_attempts = dict.fromkeys(TRIAL_PROVIDERS, 0)
        self.provider_reserved = dict.fromkeys(TRIAL_PROVIDERS, Decimal(0))
        self.total_reserved = Decimal(0)
        self.next_seq = 1

    def apply(self, raw: bytes) -> None:
        try:
            entry = json.loads(raw.decode("utf-8"), parse_constant=_no_constants)
        except (UnicodeDecodeError, ValueError) as exc:
            raise _LedgerCorrupt("record-unparseable") from exc
        if not isinstance(entry, dict) or entry.get("schema") != LEDGER_SCHEMA:
            raise _LedgerCorrupt("record-schema-invalid")
        seq = entry.get("seq")
        if type(seq) is not int or seq != self.next_seq:
            raise _LedgerCorrupt("record-seq-invalid")
        rid, provider, event = entry.get("reservation_id"), entry.get("provider"), entry.get("event")
        if not _identifier(rid) or provider not in TRIAL_PROVIDERS:
            raise _LedgerCorrupt("record-fields-invalid")
        if event == "reserve":
            self._reserve(entry, rid, provider)
        elif event in ("launch_started", "launch_failed"):
            self._outcome(entry, rid, provider, event)
        else:
            raise _LedgerCorrupt("record-event-unknown")
        self.next_seq += 1

    def _reserve(self, entry: dict, rid: str, provider: str) -> None:
        target = TrialTarget(entry.get("revision"), entry.get("manifest_digest"))
        if rid in self.records or not (_identifier(target.revision) and _identifier(target.manifest_digest)):
            raise _LedgerCorrupt("record-fields-invalid")
        if self.target is not None and target != self.target:
            raise _LedgerCorrupt("record-target-mismatch")
        raw_cost = entry.get("worst_case_cost")
        try:
            cost = parse_positive_amount(Decimal(raw_cost) if isinstance(raw_cost, str) else None)
            provider_total = _exact_add(self.provider_reserved[provider], cost)
            grand_total = _exact_add(self.total_reserved, cost)
        except (ValueError, DecimalException) as exc:
            raise _LedgerCorrupt("record-cost-invalid") from exc
        if self.provider_attempts[provider] >= MAX_ATTEMPTS_PER_PROVIDER or len(self.records) >= MAX_TOTAL_ATTEMPTS:
            raise _LedgerCorrupt("record-attempt-limit-exceeded")
        self.target = target
        self.records[rid] = ReservationRecord(rid, provider, cost, ReservationStatus.RESERVED)
        self.provider_attempts[provider] += 1
        self.provider_reserved[provider] = provider_total
        self.total_reserved = grand_total

    def _outcome(self, entry: dict, rid: str, provider: str, event: str) -> None:
        record = self.records.get(rid)
        if record is None or record.provider != provider or record.status is not ReservationStatus.RESERVED:
            raise _LedgerCorrupt("record-transition-invalid")
        if event == "launch_started":
            arm_id = entry.get("arm_id")
            if not _identifier(arm_id):
                raise _LedgerCorrupt("record-fields-invalid")
            self.records[rid] = ReservationRecord(rid, provider, record.worst_case_cost, ReservationStatus.STARTED, arm_id=arm_id)
        else:
            error_type = entry.get("error_type")
            if not _identifier(error_type):
                raise _LedgerCorrupt("record-fields-invalid")
            self.records[rid] = ReservationRecord(rid, provider, record.worst_case_cost, ReservationStatus.FAILED, error_type=error_type)

    def snapshot(self, reasons: tuple[str, ...]) -> LedgerSnapshot:
        return LedgerSnapshot(
            target=self.target,
            reservations=MappingProxyType(dict(self.records)),
            provider_attempts=MappingProxyType(dict(self.provider_attempts)),
            total_attempts=len(self.records),
            provider_reserved=MappingProxyType(dict(self.provider_reserved)),
            total_reserved=self.total_reserved,
            next_seq=self.next_seq,
            integrity_uncertain=bool(reasons),
            integrity_reasons=reasons,
        )


def _replay(data: bytes) -> LedgerSnapshot:
    state = _Replay()
    lines = data.split(b"\n")
    tail = lines.pop()
    for raw in lines:
        try:
            state.apply(raw)
        except _LedgerCorrupt as exc:
            return state.snapshot((str(exc),))
    return state.snapshot(("ledger-tail-incomplete",) if tail else ())


class TrialLedger:
    """Private append-only reservation ledger for one manual trial.

    Every launch is reserved and fsynced before the launcher runs. Reserved,
    started and failed attempts all keep their slot and worst-case cost, so a
    crash, a failed start or a peer process can never free budget. Any
    unreadable or interrupted record halts further reservations.
    """

    def __init__(
        self,
        ledger_dir: str | os.PathLike[str],
        *,
        write: Callable[[int, bytes], None] = _write_all,
        sync: Callable[[int], None] = os.fsync,
    ) -> None:
        self.dir = Path(os.path.abspath(ledger_dir))
        self.ledger_path = self.dir / LEDGER_FILE
        self.lock_path = self.dir / LOCK_FILE
        self._write = write
        self._sync = sync
        self._reject_orch_db()
        self._prepare_dir()
        for path in (self.lock_path, self.ledger_path):
            os.close(self._open(path))

    def _reject_orch_db(self) -> None:
        orch_db = os.environ.get("ORCH_DB")
        if not orch_db:
            return
        db = os.path.realpath(orch_db)
        ledger = os.path.realpath(self.dir)
        if _same_or_inside(db, ledger) or ledger == os.path.dirname(db) or _same_or_inside(ledger, db):
            raise LedgerPathError("trial ledger must not share a path with ORCH_DB")

    def _prepare_dir(self) -> None:
        try:
            os.mkdir(self.dir, 0o700)
        except FileExistsError:
            pass
        try:
            fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise LedgerPathError("trial ledger directory must be a real directory") from exc
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def _open(self, path: Path) -> int:
        created = not os.path.lexists(path)
        try:
            fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LedgerPathError(f"{path.name} must not be a symlink") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise LedgerPathError(f"{path.name} must be a regular file")
            os.fchmod(fd, 0o600)
            if created:
                self._sync_dir()
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _sync_dir(self) -> None:
        fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def _locked(self) -> Iterator[int]:
        lock_fd = self._open(self.lock_path)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            ledger_fd = self._open(self.ledger_path)
            try:
                yield ledger_fd
            finally:
                os.close(ledger_fd)
        finally:
            os.close(lock_fd)

    @staticmethod
    def _read(fd: int) -> bytes:
        chunks = []
        offset = 0
        while chunk := os.pread(fd, 1 << 16, offset):
            chunks.append(chunk)
            offset += len(chunk)
        return b"".join(chunks)

    def _append(self, fd: int, entry: dict) -> bool:
        line = json.dumps({"schema": LEDGER_SCHEMA, **entry}, separators=(",", ":"), allow_nan=False) + "\n"
        try:
            self._write(fd, line.encode("utf-8"))
            self._sync(fd)
        except OSError:
            return False
        return True

    def snapshot(self) -> LedgerSnapshot:
        with self._locked() as fd:
            return _replay(self._read(fd))

    def reserve(
        self,
        auth: PreflightAuthorization | None,
        *,
        provider: str,
        worst_case_cost: object,
        meter_probe: MeterProbe | None = None,
    ) -> LaunchBudgetDecision:
        with self._locked() as fd:
            snap = _replay(self._read(fd))
            if snap.integrity_uncertain:
                return LaunchBudgetDecision(False, ("ledger-integrity-uncertain",))
            decision = check_launch_budget(
                validate_preflight(_with_fresh_meter(auth, meter_probe)),
                provider=provider,
                worst_case_cost=worst_case_cost,
                provider_reserved=snap.provider_reserved.get(provider, Decimal(0)),
                total_reserved=snap.total_reserved,
            )
            reasons = list(decision.reasons)
            if decision.allowed and snap.target is not None and auth.target != snap.target:
                reasons.append("ledger-target-mismatch")
            if snap.provider_attempts.get(provider, 0) >= MAX_ATTEMPTS_PER_PROVIDER:
                reasons.append("provider-limit-reached")
            if snap.total_attempts >= MAX_TOTAL_ATTEMPTS:
                reasons.append("total-limit-reached")
            if reasons:
                return LaunchBudgetDecision(False, tuple(reasons), decision.worst_case_cost)
            rid = uuid.uuid4().hex
            entry = {
                "seq": snap.next_seq,
                "event": "reserve",
                "reservation_id": rid,
                "provider": provider,
                "worst_case_cost": str(decision.worst_case_cost),
                "revision": auth.target.revision,
                "manifest_digest": auth.target.manifest_digest,
            }
            if not self._append(fd, entry):
                return LaunchBudgetDecision(False, ("ledger-write-failed",), decision.worst_case_cost)
            return LaunchBudgetDecision(True, (), decision.worst_case_cost, reservation_id=rid)

    def _record_outcome(self, reservation_id: str, event: str, detail: dict) -> bool:
        with self._locked() as fd:
            snap = _replay(self._read(fd))
            record = snap.reservations.get(reservation_id)
            if snap.integrity_uncertain or record is None or record.status is not ReservationStatus.RESERVED:
                return False
            entry = {"seq": snap.next_seq, "event": event, "reservation_id": reservation_id, "provider": record.provider, **detail}
            return self._append(fd, entry)

    def record_started(self, reservation_id: str, arm_id: str) -> bool:
        return self._record_outcome(reservation_id, "launch_started", {"arm_id": arm_id})

    def record_failed(self, reservation_id: str, error_type: str) -> bool:
        return self._record_outcome(reservation_id, "launch_failed", {"error_type": error_type})

    def launch(
        self,
        auth: PreflightAuthorization | None,
        launcher: TrialLauncher,
        *,
        provider: str,
        worst_case_cost: object,
        meter_probe: MeterProbe | None = None,
    ) -> LaunchBudgetDecision:
        decision = self.reserve(auth, provider=provider, worst_case_cost=worst_case_cost, meter_probe=meter_probe)
        if not decision.allowed:
            return decision
        cost, rid = decision.worst_case_cost, decision.reservation_id
        try:
            arm_id = launcher.launch(provider, cost)
        except Exception as exc:
            self.record_failed(rid, type(exc).__name__)
            return LaunchBudgetDecision(False, ("launch-failed",), cost, reservation_id=rid)
        if not _identifier(arm_id):
            self.record_failed(rid, "InvalidArmId")
            return LaunchBudgetDecision(False, ("launch-arm-id-invalid",), cost, reservation_id=rid)
        reasons = () if self.record_started(rid, arm_id) else ("ledger-outcome-unrecorded",)
        return LaunchBudgetDecision(True, reasons, cost, arm_id, rid)
