"""Fail-closed launch gates for a manual QA provider trial (docs/architecture/qa-provider-trial.md)."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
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
class TrialPair:
    pair_id: str
    providers: tuple[str, str]


CLEAN_PAIR = TrialPair("claude-cursor-clean-v1", TRIAL_PROVIDERS)
NEON_PAIR = TrialPair("claude-gemini-neon-clean-v1", ("claude-cloud", "gemini-trial"))
TRIAL_PAIRS: Mapping[str, TrialPair] = MappingProxyType({p.pair_id: p for p in (CLEAN_PAIR, NEON_PAIR)})


def _snapshot_caps(record: BudgetApproval | PairBudgetApproval) -> None:
    if isinstance(record.provider_caps, Mapping):
        object.__setattr__(record, "provider_caps", MappingProxyType(dict(record.provider_caps)))


def _snapshot_stop(record: StopCapability | PairStopCapability) -> None:
    confirmed = record.confirmed_providers
    if isinstance(confirmed, (set, frozenset, list, tuple)) and all(isinstance(p, str) for p in confirmed):
        object.__setattr__(record, "confirmed_providers", frozenset(confirmed))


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
        _snapshot_caps(self)


@dataclass(frozen=True)
class MeterObservation:
    available: bool
    trustworthy: bool


@dataclass(frozen=True)
class StopCapability:
    confirmed_providers: frozenset[str]

    def __post_init__(self) -> None:
        _snapshot_stop(self)


@dataclass(frozen=True)
class PairOptIn:
    enabled: bool
    pair: str
    revision: str
    manifest_digest: str


@dataclass(frozen=True)
class PairBudgetApproval:
    approved: bool
    pair: str
    revision: str
    manifest_digest: str
    provider_caps: Mapping[str, object]
    total_cap: object

    def __post_init__(self) -> None:
        _snapshot_caps(self)


@dataclass(frozen=True)
class PairStopCapability:
    pair: str
    confirmed_providers: frozenset[str]

    def __post_init__(self) -> None:
        _snapshot_stop(self)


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


def _matches_target(record: OperatorOptIn | BudgetApproval | PairOptIn | PairBudgetApproval, target: TrialTarget) -> bool:
    return record.revision == target.revision and record.manifest_digest == target.manifest_digest


def _pair_mismatch(record: object, pair_type: type, pair: TrialPair) -> bool:
    if pair == CLEAN_PAIR:
        return isinstance(record, pair_type)
    return type(record) is not pair_type or record.pair != pair.pair_id


def _validate_budget(approval: BudgetApproval | PairBudgetApproval, providers: tuple[str, ...]) -> tuple[ValidatedBudget | None, list[str]]:
    caps = approval.provider_caps
    if not isinstance(caps, Mapping):
        return None, ["provider-caps-invalid"]
    reasons = []
    if set(caps) != set(providers):
        reasons.append("provider-caps-mismatch")
    parsed = {}
    for provider in providers:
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


def _stop_confirmed(stop: StopCapability | PairStopCapability, providers: tuple[str, ...]) -> bool:
    confirmed = stop.confirmed_providers
    return isinstance(confirmed, frozenset) and all(isinstance(p, str) for p in confirmed) and set(providers) <= confirmed


def validate_preflight(auth: PreflightAuthorization | None, *, pair: TrialPair = CLEAN_PAIR) -> PreflightDecision:
    if pair not in TRIAL_PAIRS.values():
        return PreflightDecision(False, ("pair-unknown",))
    if auth is None:
        return PreflightDecision(False, ("authorization-missing",))
    target = auth.target
    if target is None or not (_identifier(target.revision) and _identifier(target.manifest_digest)):
        return PreflightDecision(False, ("target-invalid",))

    reasons: list[str] = []
    opt_in = auth.opt_in
    if opt_in is None:
        reasons.append("opt-in-missing")
    elif _pair_mismatch(opt_in, PairOptIn, pair):
        reasons.append("opt-in-pair-mismatch")
    elif opt_in.enabled is not True:
        reasons.append("opt-in-disabled")
    elif not _matches_target(opt_in, target):
        reasons.append("opt-in-target-mismatch")

    budget = None
    approval = auth.approval
    if approval is None:
        reasons.append("approval-missing")
    elif _pair_mismatch(approval, PairBudgetApproval, pair):
        reasons.append("approval-pair-mismatch")
    elif approval.approved is not True:
        reasons.append("approval-not-granted")
    elif not _matches_target(approval, target):
        reasons.append("approval-target-mismatch")
    else:
        budget, budget_reasons = _validate_budget(approval, pair.providers)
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
    elif _pair_mismatch(stop, PairStopCapability, pair):
        reasons.append("stop-capability-pair-mismatch")
    elif not _stop_confirmed(stop, pair.providers):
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
    if provider not in budget.provider_caps:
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
    pair: TrialPair = CLEAN_PAIR,
) -> LaunchBudgetDecision:
    decision = check_launch_budget(
        validate_preflight(_with_fresh_meter(auth, meter_probe), pair=pair),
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


class StopReason(StrEnum):
    OPERATOR_CANCELLED = "operator_cancelled"
    ISOLATION_LOST = "isolation_lost"
    PROVIDER_OUTAGE = "provider_outage"
    TIMEOUT_EXCEEDED = "timeout_exceeded"
    RESULT_LIMIT_EXCEEDED = "result_limit_exceeded"
    BUNDLE_LIMIT_EXCEEDED = "bundle_limit_exceeded"


def operator_cancelled(stop_requested: Callable[[], bool] | None) -> bool:
    try:
        return stop_requested is not None and stop_requested() is not False
    except Exception:
        return True


class ArmStopper(Protocol):
    def request_stop(self, reservation_id: str, provider: str, arm_id: str | None, reason: StopReason) -> None: ...


class TerminalObserver(Protocol):
    def confirm_stopped(self, reservation_id: str, provider: str, arm_id: str | None) -> bool: ...


@dataclass(frozen=True)
class StopRecord:
    seq: int
    reason: StopReason
    trigger_reservation_id: str | None = None


@dataclass(frozen=True)
class StopConfirmation:
    seq: int
    reservation_id: str
    provider: str
    arm_id: str | None = None


@dataclass(frozen=True)
class StopDispatchResult:
    stopped: bool
    persisted: bool
    reasons: tuple[str, ...]
    shutdown_requested: tuple[str, ...] = ()
    shutdown_errors: tuple[str, ...] = ()
    unconfirmed_reservations: tuple[str, ...] = ()


class ArmObservationError(ValueError):
    def __init__(self, fields: tuple[str, ...], dispatch: StopDispatchResult | None) -> None:
        super().__init__("invalid arm observation: " + ", ".join(fields))
        self.fields = fields
        self.dispatch = dispatch


@dataclass(frozen=True)
class StopConfirmationResult:
    confirmed: tuple[str, ...]
    unconfirmed: tuple[str, ...]
    reasons: tuple[str, ...] = ()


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
    stop_requests: tuple[StopRecord, ...] = ()
    stop_confirmations: Mapping[str, StopConfirmation] = field(default_factory=dict)
    failed_stop_reasons: tuple[StopReason, ...] = ()
    stale_confirmations: frozenset[str] = frozenset()
    pair: TrialPair = CLEAN_PAIR

    @property
    def failed_stop_reason(self) -> StopReason | None:
        return self.failed_stop_reasons[-1] if self.failed_stop_reasons else None

    @property
    def stop_reason(self) -> StopReason | None:
        return self.stop_requests[-1].reason if self.stop_requests else self.failed_stop_reason

    @property
    def stopped(self) -> bool:
        return self.stop_reason is not None

    @property
    def start_refusal(self) -> tuple[str, ...]:
        if self.integrity_uncertain:
            return ("ledger-integrity-uncertain",)
        return ("trial-stopped",) if self.stopped else ()

    @property
    def outstanding(self) -> tuple[ReservationRecord, ...]:
        return tuple(
            record for rid, record in self.reservations.items()
            if record.status is not ReservationStatus.FAILED
            and (rid not in self.stop_confirmations or rid in self.stale_confirmations)
        )

    @property
    def unconfirmed_stops(self) -> frozenset[str]:
        return frozenset(r.reservation_id for r in self.outstanding) if self.stopped else frozenset()


def safe_summary(snapshot: LedgerSnapshot) -> dict:
    revision = snapshot.target.revision if snapshot.target else ""
    digest = snapshot.target.manifest_digest if snapshot.target else ""
    digest_pattern = r"(?:sha256:)?[0-9a-f]{64}|[0-9a-f]{16}(?::[0-9a-f]{16}){3}"
    attempts = {
        provider: f"{snapshot.provider_attempts.get(provider, 0)}/{MAX_ATTEMPTS_PER_PROVIDER}"
        for provider in snapshot.pair.providers
    }
    reserved = {provider: str(snapshot.provider_reserved.get(provider, 0)) for provider in snapshot.pair.providers}
    reasons = [stop.reason.value for stop in snapshot.stop_requests]
    seen = set(reasons)
    reasons.extend(reason.value for reason in snapshot.failed_stop_reasons if reason.value not in seen)
    unconfirmed = len(snapshot.unconfirmed_stops)
    return {
        "revision": revision if re.fullmatch(r"[0-9a-f]{40}", revision, re.IGNORECASE) else None,
        "manifest_digest": digest if re.fullmatch(digest_pattern, digest, re.IGNORECASE) else None,
        "attempts": {
            "total": f"{snapshot.total_attempts}/{MAX_TOTAL_ATTEMPTS}",
            **attempts,
            "failed_starts": sum(r.status is ReservationStatus.FAILED for r in snapshot.reservations.values()),
        },
        "spend": {
            "reserved_worst_case": {"total": str(snapshot.total_reserved), **reserved},
            "measured": "unknown",
        },
        "limits": {
            "timeout_seconds": MAX_ARM_TIMEOUT_SECONDS,
            "result_bytes": MAX_RESULT_BYTES,
            "bundle_bytes": MAX_BUNDLE_BYTES,
        },
        "stopped": snapshot.stopped,
        "stop_reasons": reasons,
        "unconfirmed_stop_count": unconfirmed,
        "integrity_uncertain": snapshot.integrity_uncertain,
        "escalation_required": unconfirmed > 0 or snapshot.integrity_uncertain or bool(snapshot.failed_stop_reasons),
    }


def _request_shutdown(stopper: ArmStopper | None, record: ReservationRecord, reason: StopReason) -> bool:
    if stopper is None:
        return False
    try:
        stopper.request_stop(record.reservation_id, record.provider, record.arm_id, reason)
    except Exception:
        return False
    return True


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


def _pair_tag(pair: TrialPair) -> dict:
    return {} if pair == CLEAN_PAIR else {"pair": pair.pair_id}


class _Replay:
    def __init__(self, pair: TrialPair) -> None:
        self.pair = pair
        self.target: TrialTarget | None = None
        self.records: dict[str, ReservationRecord] = {}
        self.provider_attempts = dict.fromkeys(pair.providers, 0)
        self.provider_reserved = dict.fromkeys(pair.providers, Decimal(0))
        self.total_reserved = Decimal(0)
        self.next_seq = 1
        self.stops: list[StopRecord] = []
        self.confirmations: dict[str, StopConfirmation] = {}
        self.invalidated_pending_confirmations: set[str] = set()

    def apply(self, raw: bytes) -> None:
        try:
            entry = json.loads(raw.decode("utf-8"), parse_constant=_no_constants)
        except (UnicodeDecodeError, ValueError) as exc:
            raise _LedgerCorrupt("record-unparseable") from exc
        if not isinstance(entry, dict) or entry.get("schema") != LEDGER_SCHEMA:
            raise _LedgerCorrupt("record-schema-invalid")
        if ({"pair": entry["pair"]} if "pair" in entry else {}) != _pair_tag(self.pair):
            raise _LedgerCorrupt("record-pair-mismatch")
        seq = entry.get("seq")
        if type(seq) is not int or seq != self.next_seq:
            raise _LedgerCorrupt("record-seq-invalid")
        rid, provider, event = entry.get("reservation_id"), entry.get("provider"), entry.get("event")
        if event == "stop_requested":
            trigger = entry.get("trigger_reservation_id")
            if trigger is not None and (not _identifier(trigger) or trigger not in self.records):
                raise _LedgerCorrupt("record-fields-invalid")
            try:
                reason = StopReason(entry.get("reason"))
            except ValueError as exc:
                raise _LedgerCorrupt("record-fields-invalid") from exc
            self.stops.append(StopRecord(seq, reason, trigger))
            if trigger is not None and trigger in self.confirmations and self.confirmations[trigger].arm_id is None:
                del self.confirmations[trigger]
                self.invalidated_pending_confirmations.add(trigger)
        elif not _identifier(rid) or provider not in self.pair.providers:
            raise _LedgerCorrupt("record-fields-invalid")
        elif event == "reserve":
            if self.stops:
                raise _LedgerCorrupt("record-after-stop")
            self._reserve(entry, rid, provider)
        elif event == "late_arm_discovered":
            if (
                (rid not in self.confirmations or self.confirmations[rid].arm_id is not None)
                and rid not in self.invalidated_pending_confirmations
            ):
                raise _LedgerCorrupt("record-transition-invalid")
            self._outcome(entry, rid, provider, "launch_started")
            self.confirmations.pop(rid, None)
            self.invalidated_pending_confirmations.discard(rid)
        elif rid in self.confirmations:
            raise _LedgerCorrupt("record-transition-invalid")
        elif event == "stop_confirmed":
            record = self.records.get(rid)
            if not self.stops or record is None or record.status is ReservationStatus.FAILED:
                raise _LedgerCorrupt("record-transition-invalid")
            if record.provider != provider or "arm_id" not in entry or entry["arm_id"] != record.arm_id:
                raise _LedgerCorrupt("record-transition-invalid")
            self.confirmations[rid] = StopConfirmation(seq, rid, provider, record.arm_id)
            self.invalidated_pending_confirmations.discard(rid)
        elif event in ("launch_started", "launch_failed"):
            self._outcome(entry, rid, provider, event)
            self.invalidated_pending_confirmations.discard(rid)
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
            stop_requests=tuple(self.stops),
            stop_confirmations=MappingProxyType(dict(self.confirmations)),
            pair=self.pair,
        )


def _replay(data: bytes, pair: TrialPair) -> LedgerSnapshot:
    state = _Replay(pair)
    lines = data.split(b"\n")
    tail = lines.pop()
    for raw in lines:
        try:
            state.apply(raw)
        except _LedgerCorrupt as exc:
            return state.snapshot((str(exc),))
    return state.snapshot(("ledger-tail-incomplete",) if tail else ())


class TrialLedger:
    """Private append-only ledger that reserves each slot and worst-case cost before launch; nothing is ever refunded."""

    def __init__(
        self,
        ledger_dir: str | os.PathLike[str],
        *,
        pair: TrialPair = CLEAN_PAIR,
        write: Callable[[int, bytes], None] = _write_all,
        sync: Callable[[int], None] = os.fsync,
    ) -> None:
        self.dir = Path(os.path.abspath(ledger_dir))
        self.ledger_path = self.dir / LEDGER_FILE
        self.lock_path = self.dir / LOCK_FILE
        self.pair = pair
        self._write = write
        self._sync = sync
        self._failed_stops: list[StopReason] = []
        self._failed_late_confirm_seqs: set[int] = set()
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
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _sync_names(self) -> bool:
        """Persist the ledger's name and its directory's name; an earlier initializer may have died before doing so."""
        try:
            for path in (self.dir, self.dir.parent):
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    self._sync(fd)
                finally:
                    os.close(fd)
        except OSError:
            return False
        return True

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
        line = json.dumps({"schema": LEDGER_SCHEMA, **_pair_tag(self.pair), **entry}, separators=(",", ":"), allow_nan=False) + "\n"
        try:
            self._write(fd, line.encode("utf-8"))
            self._sync(fd)
        except OSError:
            return False
        return True

    def _touch_marker(self, name: str) -> bool:
        try:
            fd = os.open(self.dir / name, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        except OSError:
            return False
        return True

    def _mark_failed_stops(self, reasons: tuple[StopReason, ...]) -> bool:
        all_synced = True
        for reason in reasons:
            if reason not in self._failed_stops:
                self._failed_stops.append(reason)
            if not self._touch_marker(f"stop-failed-{reason}"):
                all_synced = False
        if not self._sync_names():
            all_synced = False
        return all_synced

    def _mark_failed_late_arm(self, confirm_seq: int) -> bool:
        self._failed_late_confirm_seqs.add(confirm_seq)
        created = self._touch_marker(f"late-arm-failed-{confirm_seq}")
        return self._sync_names() and created

    def _snapshot(self, fd: int) -> LedgerSnapshot:
        snap = _replay(self._read(fd), self.pair)
        marker_unreadable = False
        try:
            names = set(os.listdir(self.dir))
        except OSError:
            names = set()
            marker_unreadable = True
        failed = tuple(
            dict.fromkeys(
                (*self._failed_stops, *(r for r in StopReason if f"stop-failed-{r}" in names))
            )
        )
        stale = frozenset(
            rid
            for rid, conf in snap.stop_confirmations.items()
            if conf.arm_id is None
            and (conf.seq in self._failed_late_confirm_seqs or f"late-arm-failed-{conf.seq}" in names)
        )
        integrity_reasons = (
            (*snap.integrity_reasons, "stop-marker-unreadable")
            if marker_unreadable and "stop-marker-unreadable" not in snap.integrity_reasons
            else snap.integrity_reasons
        )
        if not failed and not stale and not marker_unreadable:
            return snap
        return replace(
            snap,
            integrity_uncertain=snap.integrity_uncertain or marker_unreadable,
            integrity_reasons=integrity_reasons,
            failed_stop_reasons=failed,
            stale_confirmations=stale,
        )

    def snapshot(self) -> LedgerSnapshot:
        with self._locked() as fd:
            return self._snapshot(fd)

    def reserve(
        self,
        auth: PreflightAuthorization | None,
        *,
        provider: str,
        worst_case_cost: object,
        meter_probe: MeterProbe | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> LaunchBudgetDecision:
        with self._locked() as fd:
            snap = self._snapshot(fd)
            if snap.start_refusal:
                return LaunchBudgetDecision(False, snap.start_refusal)
            if operator_cancelled(stop_requested):
                return LaunchBudgetDecision(False, (StopReason.OPERATOR_CANCELLED.value,))
            decision = check_launch_budget(
                validate_preflight(_with_fresh_meter(auth, meter_probe), pair=self.pair),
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
            if not self._sync_names():
                return LaunchBudgetDecision(False, ("ledger-write-failed",), decision.worst_case_cost)
            if operator_cancelled(stop_requested):
                return LaunchBudgetDecision(False, (StopReason.OPERATOR_CANCELLED.value,))
            if not self._append(fd, entry):
                return LaunchBudgetDecision(False, ("ledger-write-failed",), decision.worst_case_cost)
            return LaunchBudgetDecision(True, (), decision.worst_case_cost, reservation_id=rid)

    def _record_outcome(
        self, reservation_id: str, event: str, detail: dict,
    ) -> tuple[bool, ReservationRecord | None, StopReason | None]:
        with self._locked() as fd:
            snap = self._snapshot(fd)
            record = snap.reservations.get(reservation_id)
            if record is None or record.status is not ReservationStatus.RESERVED:
                return False, None, snap.stop_reason
            conf = snap.stop_confirmations.get(reservation_id)
            if snap.integrity_uncertain:
                if event == "launch_started" and conf is not None and conf.arm_id is None:
                    self._mark_failed_late_arm(conf.seq)
                return False, record, snap.stop_reason
            if conf is not None:
                if event != "launch_started":
                    return False, None, snap.stop_reason
                event = "late_arm_discovered"
            entry = {"seq": snap.next_seq, "event": event, "reservation_id": reservation_id, "provider": record.provider, **detail}
            recorded = self._append(fd, entry)
            if not recorded and conf is not None and conf.arm_id is None:
                self._mark_failed_late_arm(conf.seq)
            return recorded, record, snap.stop_reason

    def record_started(self, reservation_id: str, arm_id: str, *, stopper: ArmStopper | None = None) -> bool:
        if not _identifier(arm_id):
            return False
        recorded, record, stop_reason = self._record_outcome(reservation_id, "launch_started", {"arm_id": arm_id})
        if stop_reason is not None and record is not None:
            started = replace(record, status=ReservationStatus.STARTED, arm_id=arm_id)
            _request_shutdown(stopper, started, stop_reason)
        return recorded

    def record_failed(self, reservation_id: str, error_type: str) -> bool:
        if not _identifier(error_type):
            return False
        recorded, _, _ = self._record_outcome(reservation_id, "launch_failed", {"error_type": error_type})
        return recorded

    def request_stop(
        self,
        reason: StopReason,
        *,
        stopper: ArmStopper | None = None,
        trigger_reservation_id: str | None = None,
    ) -> StopDispatchResult:
        if not isinstance(reason, StopReason):
            raise ValueError("expected a StopReason")
        return self._request_stops((reason,), stopper, trigger_reservation_id)

    def observe_arm_limits(
        self,
        *,
        reservation_id: str,
        elapsed_seconds: object = 0,
        result_bytes: object = 0,
        bundle_bytes: object = 0,
        stopper: ArmStopper | None = None,
    ) -> StopDispatchResult:
        snap = self.snapshot()
        record = snap.reservations.get(reservation_id) if _identifier(reservation_id) else None
        started = record is not None and record.status is ReservationStatus.STARTED
        pending = record is not None and record.status is ReservationStatus.RESERVED
        invalid: list[str] = []
        reasons: list[StopReason] = []
        limits = (
            ("elapsed_seconds", elapsed_seconds, MAX_ARM_TIMEOUT_SECONDS, StopReason.TIMEOUT_EXCEEDED),
            ("result_bytes", result_bytes, MAX_RESULT_BYTES, StopReason.RESULT_LIMIT_EXCEEDED),
            ("bundle_bytes", bundle_bytes, MAX_BUNDLE_BYTES, StopReason.BUNDLE_LIMIT_EXCEEDED),
        )
        for name, value, cap, reason in limits:
            try:
                if parse_non_negative_amount(value) > cap:
                    reasons.append(reason)
            except ValueError:
                invalid.append(name)
        valid_ref = started or (pending and bool(reasons))
        if not valid_ref:
            invalid.insert(0, "reservation_id")
        dispatch = None
        if reasons:
            dispatch = self._request_stops(tuple(reasons), stopper, reservation_id if valid_ref else None)
        if invalid:
            raise ArmObservationError(tuple(invalid), dispatch)
        if dispatch is not None:
            return dispatch
        persisted = bool(snap.stop_requests) and not snap.failed_stop_reasons and not snap.integrity_uncertain
        status_reasons = snap.integrity_reasons or (("ledger-write-failed",) if snap.stopped and not persisted else ())
        return StopDispatchResult(
            snap.stopped,
            persisted,
            status_reasons,
            unconfirmed_reservations=tuple(sorted(snap.unconfirmed_stops)),
        )

    def _request_stops(
        self, reasons: tuple[StopReason, ...], stopper: ArmStopper | None, trigger: str | None,
    ) -> StopDispatchResult:
        with self._locked() as fd:
            snap = self._snapshot(fd)
            errors = list(snap.integrity_reasons)
            trigger_conf = snap.stop_confirmations.get(trigger) if trigger is not None else None
            if trigger_conf is not None and trigger_conf.arm_id is not None:
                trigger_conf = None
            unpersisted: tuple[StopReason, ...] = ()
            foreign = snap.next_seq == 1 and snap.integrity_reasons == ("record-pair-mismatch",)
            if errors:
                unpersisted = () if foreign else reasons
            else:
                if trigger is not None and (not _identifier(trigger) or trigger not in snap.reservations):
                    raise ValueError("unknown trigger reservation")
                if not self._sync_names():
                    errors.append("ledger-write-failed")
                    unpersisted = reasons
                else:
                    for idx, reason in enumerate(reasons):
                        entry = {"seq": snap.next_seq + idx, "event": "stop_requested", "reason": reason}
                        if trigger is not None:
                            entry["trigger_reservation_id"] = trigger
                        if not self._append(fd, entry):
                            errors.append("ledger-write-failed")
                            unpersisted = reasons[idx:]
                            break
            marker_failed = False
            if unpersisted and not self._mark_failed_stops(unpersisted):
                marker_failed = True
            if unpersisted and trigger_conf is not None and not self._mark_failed_late_arm(trigger_conf.seq):
                marker_failed = True
            if marker_failed:
                errors.append("stop-marker-write-failed")
            if trigger_conf is not None and trigger is not None:
                snap = replace(snap, stale_confirmations=snap.stale_confirmations | {trigger})
            outstanding = snap.outstanding

        requested, failed = [], []
        for record in outstanding:
            if _request_shutdown(stopper, record, reasons[-1]):
                requested.append(record.reservation_id)
            else:
                failed.append(record.reservation_id)
        return StopDispatchResult(
            True, not errors, tuple(errors), tuple(requested), tuple(failed),
            tuple(record.reservation_id for record in outstanding),
        )

    def confirm_stop(self, observer: TerminalObserver) -> StopConfirmationResult:
        snap = self.snapshot()
        if not snap.stop_requests or snap.integrity_uncertain or snap.failed_stop_reasons:
            reason = "ledger-write-failed" if snap.stopped else "trial-not-stopped"
            return StopConfirmationResult((), tuple(sorted(snap.unconfirmed_stops)), snap.integrity_reasons or (reason,))
        confirmed = []
        errors = []
        for record in snap.outstanding:
            rid = record.reservation_id
            if rid in snap.stale_confirmations:
                if "ledger-write-failed" not in errors:
                    errors.append("ledger-write-failed")
                continue
            try:
                if observer.confirm_stopped(rid, record.provider, record.arm_id) is not True:
                    continue
            except Exception:
                errors.append("terminal-observation-failed")
                continue
            with self._locked() as fd:
                current = self._snapshot(fd)
                if current.integrity_uncertain or current.failed_stop_reasons:
                    errors.extend(current.integrity_reasons or ("ledger-write-failed",))
                    break
                if rid in current.stale_confirmations:
                    if "ledger-write-failed" not in errors:
                        errors.append("ledger-write-failed")
                    continue
                if current.stop_requests != snap.stop_requests:
                    break
                if rid not in current.unconfirmed_stops or current.reservations[rid] != record:
                    continue
                entry = {
                    "seq": current.next_seq, "event": "stop_confirmed", "reservation_id": rid,
                    "provider": record.provider, "arm_id": record.arm_id,
                }
                if not self._append(fd, entry):
                    errors.append("ledger-write-failed")
                    break
                confirmed.append(rid)
        return StopConfirmationResult(tuple(confirmed), tuple(sorted(self.snapshot().unconfirmed_stops)), tuple(errors))

    def launch(
        self,
        auth: PreflightAuthorization | None,
        launcher: TrialLauncher,
        *,
        provider: str,
        worst_case_cost: object,
        meter_probe: MeterProbe | None = None,
        stopper: ArmStopper | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> LaunchBudgetDecision:
        decision = self.reserve(
            auth, provider=provider, worst_case_cost=worst_case_cost,
            meter_probe=meter_probe, stop_requested=stop_requested,
        )
        if not decision.allowed:
            return decision
        cost, rid = decision.worst_case_cost, decision.reservation_id
        refusal = self.snapshot().start_refusal
        if refusal:
            return LaunchBudgetDecision(False, refusal, cost, reservation_id=rid)
        if operator_cancelled(stop_requested):
            self.record_failed(rid, "OperatorCancelled")
            return LaunchBudgetDecision(False, (StopReason.OPERATOR_CANCELLED.value,), cost, reservation_id=rid)
        try:
            arm_id = launcher.launch(provider, cost)
        except Exception as exc:
            self.record_failed(rid, type(exc).__name__)
            return LaunchBudgetDecision(False, ("launch-failed",), cost, reservation_id=rid)
        if not _identifier(arm_id):
            self.record_failed(rid, "InvalidArmId")
            return LaunchBudgetDecision(False, ("launch-arm-id-invalid",), cost, reservation_id=rid)
        recorded, _, stop_reason = self._record_outcome(rid, "launch_started", {"arm_id": arm_id})
        reasons = () if recorded else ("ledger-outcome-unrecorded",)
        if stop_reason is not None:
            reasons = ("trial-stopped-during-launch", *reasons)
            record = ReservationRecord(rid, provider, cost, ReservationStatus.STARTED, arm_id)
            if not _request_shutdown(stopper, record, stop_reason):
                reasons += ("shutdown-request-failed",)
            return LaunchBudgetDecision(False, reasons, cost, arm_id, rid)
        return LaunchBudgetDecision(True, reasons, cost, arm_id, rid)
