from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Generic, Literal, NoReturn, TypeVar

from lib.eval_prompt_cost import measure_prompt
from lib.experiment_spec import (
    Assignment,
    AssignmentSubject,
    ExperimentSpec,
    ExperimentSpecError,
    VersionedArtifact,
    assign_experiment,
)
from lib.post_ship import UNKNOWN
from lib.redact_output import redact_output

T = TypeVar("T")

SCHEMA_VERSION = 1
DEFAULT_MAX_TEXT_BYTES = 1024
DEFAULT_MAX_RECORD_BYTES = 8192
DEFAULT_MAX_STORE_RECORDS = 500
DEFAULT_MAX_STORE_BYTES = 1_048_576
DEFAULT_MAX_INFLIGHT = 8
DEFAULT_TIMEOUT_SECONDS = 5.0
_MAX_COLLECTION_ITEMS = 32
_MAX_NESTING_DEPTH = 4
INTERPRETATION = (
    "opt-in shadow comparison off the dispatch path; never affects worker selection or delivery"
)

ShadowSource = Literal["recorded", "live"]
ShadowStatus = Literal["recorded", "skipped", "interrupted", "timed_out", "error", "storage_full"]


class ShadowError(ValueError):
    """Raised when shadow experiment configuration or bounds are invalid."""


class ModelUnavailableError(RuntimeError):
    """Raised when a candidate shadow model cannot be reached or initialized."""


class ShadowInterruptedError(RuntimeError):
    """Raised when a shadow comparison is cancelled or interrupted."""


class DeliveryForbiddenError(RuntimeError):
    """Raised if shadow execution attempts to produce a delivery."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_finite_non_negative(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0.0


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", True
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
    prefix = encoded[: max_bytes - 3].decode("utf-8", errors="ignore")
    return prefix + "...", True


def _redact_text(text: str, max_bytes: int) -> tuple[str, bool]:
    redacted = redact_output(text)
    return _truncate_utf8(redacted, max_bytes)


def _redact_value(value: Any, max_bytes: int, depth: int = 0) -> tuple[Any, bool]:
    if value is None or isinstance(value, bool):
        return value, False
    if isinstance(value, int):
        return value, False
    if isinstance(value, float):
        return (value, False) if math.isfinite(value) else (UNKNOWN, True)
    if isinstance(value, str):
        return _redact_text(value, max_bytes)
    if depth >= _MAX_NESTING_DEPTH:
        return _redact_text(str(value), max_bytes)
    truncated = False
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        items = list(value.items())
        if len(items) > _MAX_COLLECTION_ITEMS:
            items = items[:_MAX_COLLECTION_ITEMS]
            truncated = True
        for raw_key, raw_val in items:
            key_text, key_cut = _redact_text(str(raw_key), min(max_bytes, 128))
            val_clean, val_cut = _redact_value(raw_val, max_bytes, depth + 1)
            out[key_text] = val_clean
            truncated = truncated or key_cut or val_cut
        return out, truncated
    if isinstance(value, (list, tuple)):
        seq = list(value)
        if len(seq) > _MAX_COLLECTION_ITEMS:
            seq = seq[:_MAX_COLLECTION_ITEMS]
            truncated = True
        cleaned: list[Any] = []
        for item in seq:
            item_clean, item_cut = _redact_value(item, max_bytes, depth + 1)
            cleaned.append(item_clean)
            truncated = truncated or item_cut
        return cleaned, truncated
    return _redact_text(str(value), max_bytes)


def _encode_json(record: Mapping[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _bound_record(record: dict[str, Any], max_record_bytes: int) -> tuple[dict[str, Any], bytes]:
    encoded = _encode_json(record)
    if len(encoded) <= max_record_bytes:
        return record, encoded

    record = {
        key: dict(val) if key in ("baseline", "treatment") and isinstance(val, dict) else val
        for key, val in record.items()
    }
    record["truncated"] = True
    for arm in ("treatment", "baseline"):
        body = record.get(arm)
        if isinstance(body, dict) and "metadata" in body:
            body["metadata"] = {}
    encoded = _encode_json(record)
    if len(encoded) <= max_record_bytes:
        return record, encoded

    for arm in ("treatment", "baseline"):
        body = record.get(arm)
        if isinstance(body, dict):
            body["preview"] = ""
    encoded = _encode_json(record)
    if len(encoded) <= max_record_bytes:
        return record, encoded

    for arm in ("treatment", "baseline"):
        body = record.get(arm)
        if isinstance(body, dict):
            body["summary"], _ = _truncate_utf8(str(body.get("summary", "")), 64)
            body["obligations_missing"] = []
    if isinstance(record.get("error"), str):
        record["error"], _ = _truncate_utf8(record["error"], 64)
    encoded = _encode_json(record)
    if len(encoded) <= max_record_bytes:
        return record, encoded

    for arm in ("treatment", "baseline"):
        body = record.get(arm)
        if isinstance(body, dict):
            record[arm] = {
                "prompt_sha256": body.get("prompt_sha256"),
                "prompt_bytes": body.get("prompt_bytes"),
            }
    return record, _encode_json(record)


@dataclass(frozen=True)
class ModelDescriptor:
    model_id: str
    provider: str = "local"
    available: bool = True
    paid: bool = False


@dataclass(frozen=True)
class ShadowBounds:
    max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES
    max_store_records: int = DEFAULT_MAX_STORE_RECORDS
    max_store_bytes: int = DEFAULT_MAX_STORE_BYTES
    max_inflight: int = DEFAULT_MAX_INFLIGHT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        for name in ("max_text_bytes", "max_record_bytes", "max_store_records", "max_store_bytes", "max_inflight"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ShadowError(f"{name} must be a positive integer")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0.0
        ):
            raise ShadowError("timeout_seconds must be a finite number > 0")


@dataclass(frozen=True)
class ShadowSample:
    sample_id: str
    subject: AssignmentSubject
    source: ShadowSource = "live"
    payload: Mapping[str, Any] = field(default_factory=dict)
    private: bool = False
    delivery_key: str | None = None
    replayed: bool = False
    estimated_cost_usd: float = 0.0
    timestamp: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sample_id, str) or not self.sample_id.strip():
            raise ShadowError("sample_id must be a non-empty string")
        if self.source not in ("recorded", "live"):
            raise ShadowError("source must be 'recorded' or 'live'")
        if not _is_finite_non_negative(self.estimated_cost_usd):
            raise ShadowError("estimated_cost_usd must be a finite number >= 0")
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True)
class InitResult:
    prompt: str = ""
    summary: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    model_id: str | None = None
    obligations_missing: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _is_finite_non_negative(self.cost_usd):
            raise ShadowError("cost_usd must be a finite number >= 0")


@dataclass(frozen=True)
class ShadowExecutionContext:
    experiment_id: str
    sample_id: str
    artifact: VersionedArtifact
    cancel_event: threading.Event
    allow_delivery: Literal[False] = False

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def deliver(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        raise DeliveryForbiddenError("shadow execution cannot produce a delivery")


Initializer = Callable[[ShadowSample, ShadowExecutionContext], InitResult | str]


@dataclass(frozen=True)
class VariantRunner:
    artifact: VersionedArtifact
    initialize: Initializer
    model: ModelDescriptor | None = None


@dataclass(frozen=True)
class StoreWriteResult:
    stored: bool
    reason: str
    bytes_written: int = 0


class ShadowComparisonStore:
    """Thread-safe, size-bounded comparison store with optional JSONL persistence."""

    def __init__(
        self,
        *,
        path: str | Path | None = None,
        max_records: int = DEFAULT_MAX_STORE_RECORDS,
        max_total_bytes: int = DEFAULT_MAX_STORE_BYTES,
        max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
    ) -> None:
        for name, value in (
            ("max_records", max_records),
            ("max_total_bytes", max_total_bytes),
            ("max_record_bytes", max_record_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ShadowError(f"{name} must be a positive integer")
        self._path = Path(path) if path is not None else None
        self._max_records = max_records
        self._max_total_bytes = max_total_bytes
        self._max_record_bytes = max_record_bytes
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._total_bytes = self._existing_file_bytes()
        self._dropped_count = 0

    def _existing_file_bytes(self) -> int:
        if self._path is None:
            return 0
        try:
            return self._path.stat().st_size if self._path.is_file() else 0
        except OSError:
            return 0

    def _append_line(self, line: bytes) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("ab") as handle:
            handle.write(line)

    def write(self, record: dict[str, Any]) -> StoreWriteResult:
        bounded, encoded = _bound_record(dict(record), self._max_record_bytes)
        line = encoded + b"\n"
        with self._lock:
            if (
                len(encoded) > self._max_record_bytes
                or len(self._records) >= self._max_records
                or self._total_bytes + len(line) > self._max_total_bytes
            ):
                self._dropped_count += 1
                return StoreWriteResult(stored=False, reason="storage_full", bytes_written=0)
            try:
                self._append_line(line)
            except OSError:
                self._dropped_count += 1
                return StoreWriteResult(stored=False, reason="storage_full", bytes_written=0)
            self._records.append(bounded)
            self._total_bytes += len(line)
            return StoreWriteResult(stored=True, reason="stored", bytes_written=len(line))

    def records(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(self._records)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def dropped_count(self) -> int:
        with self._lock:
            return self._dropped_count


class ShadowBudgetTracker:
    """Enforces ExperimentSpec.limits across shadow samples, units, cost, and duration."""

    def __init__(self, spec: ExperimentSpec) -> None:
        self._limits = spec.limits
        self._lock = threading.Lock()
        self._samples_used = 0
        self._budget_usd_spent = 0.0
        self._unit_counts: Counter[str] = Counter()
        self._started_at: datetime | None = None

    def _check_locked(self, allocation_key: str, estimated_cost_usd: float, now: datetime) -> str | None:
        if self._started_at is not None:
            elapsed = now - self._started_at
            if elapsed >= timedelta(days=self._limits.max_duration_days):
                return "budget_exhausted:max_duration_days"
        if self._limits.max_shadow_samples is not None and self._samples_used >= self._limits.max_shadow_samples:
            return "budget_exhausted:max_shadow_samples"
        if allocation_key not in self._unit_counts and len(self._unit_counts) >= self._limits.max_units:
            return "budget_exhausted:max_units"
        if self._limits.max_budget_usd is not None:
            if self._budget_usd_spent >= self._limits.max_budget_usd or (
                estimated_cost_usd > 0.0
                and self._budget_usd_spent + estimated_cost_usd > self._limits.max_budget_usd
            ):
                return "budget_exhausted:max_budget_usd"
        return None

    def try_reserve(self, allocation_key: str, estimated_cost_usd: float, now: datetime) -> str | None:
        with self._lock:
            reason = self._check_locked(allocation_key, estimated_cost_usd, now)
            if reason is not None:
                return reason
            if self._started_at is None:
                self._started_at = now
            self._unit_counts[allocation_key] += 1
            self._samples_used += 1
            self._budget_usd_spent += estimated_cost_usd
            return None

    def release(self, allocation_key: str, estimated_cost_usd: float) -> None:
        with self._lock:
            self._samples_used = max(0, self._samples_used - 1)
            self._budget_usd_spent = max(0.0, self._budget_usd_spent - estimated_cost_usd)
            if self._unit_counts[allocation_key] <= 1:
                self._unit_counts.pop(allocation_key, None)
            else:
                self._unit_counts[allocation_key] -= 1

    def settle_cost(self, estimated_cost_usd: float, actual_cost_usd: float) -> None:
        with self._lock:
            self._budget_usd_spent = max(0.0, self._budget_usd_spent - estimated_cost_usd + actual_cost_usd)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "samples_used": self._samples_used,
                "max_shadow_samples": self._limits.max_shadow_samples,
                "units_used": len(self._unit_counts),
                "max_units": self._limits.max_units,
                "budget_usd_spent": round(self._budget_usd_spent, 6),
                "max_budget_usd": self._limits.max_budget_usd,
                "max_duration_days": self._limits.max_duration_days,
            }


@dataclass(frozen=True)
class ShadowOutcome:
    status: ShadowStatus
    reason: str
    candidate_ran: bool = False
    stored: bool = False
    record: dict[str, Any] | None = None
    error: str | None = None


class ShadowHandle:
    """Non-blocking handle for an off-path shadow comparison."""

    def __init__(self, *, cancel_event: threading.Event | None = None, condition: threading.Condition | None = None) -> None:
        self._cancel_event = cancel_event or threading.Event()
        self._condition = condition or threading.Condition()
        self._done = threading.Event()
        self._outcome: ShadowOutcome | None = None

    @classmethod
    def resolved(cls, outcome: ShadowOutcome) -> ShadowHandle:
        handle = cls()
        handle._resolve(outcome)
        return handle

    def _resolve(self, outcome: ShadowOutcome) -> None:
        self._outcome = outcome
        self._done.set()

    def done(self) -> bool:
        return self._done.is_set()

    def cancel(self) -> bool:
        if self._done.is_set():
            return False
        self._cancel_event.set()
        with self._condition:
            self._condition.notify_all()
        return True

    def result(self, timeout: float | None = None) -> ShadowOutcome:
        if not self._done.wait(timeout=timeout):
            raise TimeoutError("shadow comparison did not finish before wait timeout")
        assert self._outcome is not None
        return self._outcome


@dataclass(frozen=True)
class WorkerSelectionResult(Generic[T]):
    decision: T
    active_artifact: VersionedArtifact | None
    shadow: ShadowHandle
    delivered: bool = False
    delivery_skipped_reason: str | None = None


def _normalize_init(raw: InitResult | str) -> InitResult:
    if isinstance(raw, InitResult):
        return raw
    if isinstance(raw, str):
        return InitResult(prompt=raw)
    raise ShadowError(f"variant initializer must return InitResult or str, got {type(raw).__name__}")


def _measure_arm(
    role: str,
    result: InitResult,
    max_text_bytes: int,
    *,
    duration_ms: float | None = None,
) -> tuple[dict[str, Any], bool]:
    cost = measure_prompt(role, result.prompt)
    preview, preview_cut = _redact_text(result.prompt, max_text_bytes)
    summary, summary_cut = _redact_text(result.summary, max_text_bytes)
    metadata, metadata_cut = _redact_value(result.metadata, max_text_bytes)
    missing: list[str] = []
    missing_cut = False
    for item in result.obligations_missing[:_MAX_COLLECTION_ITEMS]:
        clean, cut = _redact_text(str(item), min(max_text_bytes, 128))
        missing.append(clean)
        missing_cut = missing_cut or cut
    if len(result.obligations_missing) > _MAX_COLLECTION_ITEMS:
        missing_cut = True
    payload: dict[str, Any] = {
        "prompt_sha256": _sha256_text(result.prompt),
        "prompt_bytes": {
            "total_bytes": cost.rendered.total_bytes,
            "unique_bytes": cost.rendered.unique_bytes,
            "redundant_bytes": cost.rendered.redundant_bytes,
        },
        "estimated_tokens": cost.estimated_tokens,
        "preview": preview,
        "summary": summary,
        "metadata": metadata,
        "obligations_missing": missing,
        "cost_usd": round(result.cost_usd, 6),
    }
    if result.model_id is not None:
        model_text, model_cut = _redact_text(result.model_id, min(max_text_bytes, 128))
        payload["model_id"] = model_text
        missing_cut = missing_cut or model_cut
    if duration_ms is not None:
        payload["duration_ms"] = round(duration_ms, 2)
    return payload, (preview_cut or summary_cut or metadata_cut or missing_cut)


def _compare_arms(baseline: dict[str, Any] | None, treatment: dict[str, Any] | None) -> dict[str, Any]:
    if baseline is None or treatment is None:
        return {
            "prompt_bytes_delta": UNKNOWN,
            "estimated_tokens_delta": UNKNOWN,
            "same_prompt_sha256": UNKNOWN,
            "new_missing_obligations": list(treatment.get("obligations_missing", ())) if treatment else [],
        }
    base_bytes = baseline["prompt_bytes"]["total_bytes"]
    treat_bytes = treatment["prompt_bytes"]["total_bytes"]
    base_missing = set(baseline.get("obligations_missing", ()))
    return {
        "prompt_bytes_delta": treat_bytes - base_bytes,
        "estimated_tokens_delta": treatment["estimated_tokens"] - baseline["estimated_tokens"],
        "same_prompt_sha256": baseline["prompt_sha256"] == treatment["prompt_sha256"],
        "new_missing_obligations": [
            item for item in treatment.get("obligations_missing", ()) if item not in base_missing
        ],
    }


class ShadowRunner:
    """Runs opt-in shadow comparisons off the dispatch path without altering worker selection."""

    def __init__(
        self,
        *,
        spec: ExperimentSpec | None = None,
        baseline: VariantRunner | None = None,
        treatment: VariantRunner | None = None,
        store: ShadowComparisonStore | None = None,
        bounds: ShadowBounds | None = None,
        model_available: Callable[[ModelDescriptor], bool] | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._bounds = bounds or ShadowBounds()
        if spec is not None:
            if baseline is not None and baseline.artifact != spec.baseline:
                raise ShadowError("baseline variant does not match spec.baseline")
            if treatment is not None and treatment.artifact != spec.treatment:
                raise ShadowError("treatment variant does not match spec.treatment")
        self._spec = spec
        self._baseline = baseline
        self._treatment = treatment
        self._store = store or ShadowComparisonStore(
            max_records=self._bounds.max_store_records,
            max_total_bytes=self._bounds.max_store_bytes,
            max_record_bytes=self._bounds.max_record_bytes,
        )
        self._model_available = model_available
        self._clock = clock
        self._budget = ShadowBudgetTracker(spec) if spec is not None else None
        self._lock = threading.Lock()
        self._inflight = 0
        self._active_handles: set[ShadowHandle] = set()
        self._seen_samples: set[tuple[str, str]] = set()
        self._delivered_keys: set[str] = set()
        self._closed = False

    def __enter__(self) -> ShadowRunner:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _preflight(self, sample: ShadowSample) -> tuple[Assignment | None, str | None]:
        spec = self._spec
        if spec is None or spec.mode == "off":
            return None, "experiment_off"
        if spec.mode != "shadow":
            return None, f"mode_{spec.mode}"
        if self._treatment is None:
            return None, "no_treatment_variant"
        if sample.private:
            return None, "private_data_excluded"
        if sample.source == "live" and not sample.subject.opted_in:
            return None, "not_opted_in"
        try:
            assignment = assign_experiment(spec, sample.subject)
        except ExperimentSpecError:
            return None, "invalid_subject"
        if not assignment.assigned:
            return None, assignment.reason
        if assignment.candidate_artifact is None:
            return assignment, assignment.reason
        model = self._treatment.model
        if model is not None:
            if model.paid:
                return assignment, "paid_provider_disabled"
            if not model.available:
                return assignment, "model_unavailable"
        return assignment, None

    def _run_bounded(
        self,
        variant: VariantRunner,
        sample: ShadowSample,
        ctx: ShadowExecutionContext,
        condition: threading.Condition,
        deadline: float,
    ) -> tuple[InitResult | None, ShadowStatus | None, str | None]:
        holder: dict[str, Any] = {}
        finished = threading.Event()

        def target() -> None:
            try:
                holder["result"] = _normalize_init(variant.initialize(sample, ctx))
            except Exception as exc:
                holder["error"] = exc
            finally:
                finished.set()
                with condition:
                    condition.notify_all()

        worker = threading.Thread(target=target, daemon=True)
        worker.start()

        with condition:
            while not finished.is_set() and not ctx.cancel_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    ctx.cancel_event.set()
                    return None, "timed_out", "timeout"
                condition.wait(timeout=remaining)

        if not finished.is_set() and ctx.cancel_event.is_set():
            return None, "interrupted", "cancelled"

        if "error" in holder:
            exc = holder["error"]
            if isinstance(exc, ModelUnavailableError):
                return None, "skipped", "model_unavailable"
            if isinstance(exc, (ShadowInterruptedError, InterruptedError)):
                return None, "interrupted", "interrupted"
            if isinstance(exc, TimeoutError):
                return None, "timed_out", "timeout"
            clean_err, _ = _redact_text(f"{type(exc).__name__}: {exc}", self._bounds.max_text_bytes)
            return None, "error", clean_err

        return holder.get("result"), None, None

    def _check_model_available(
        self,
        model: ModelDescriptor,
        condition: threading.Condition,
        cancel_event: threading.Event,
        deadline: float,
    ) -> tuple[bool, ShadowStatus | None, str | None]:
        probe = self._model_available
        if probe is None:
            return True, None, None
        holder: dict[str, Any] = {}
        finished = threading.Event()

        def target() -> None:
            try:
                holder["ok"] = bool(probe(model))
            except Exception:
                holder["ok"] = False
            finally:
                finished.set()
                with condition:
                    condition.notify_all()

        thread = threading.Thread(target=target, daemon=True)
        thread.start()

        with condition:
            while not finished.is_set() and not cancel_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    cancel_event.set()
                    return False, "skipped", "model_unavailable"
                condition.wait(timeout=remaining)

        if not finished.is_set():
            return False, "interrupted", "cancelled"
        if not holder.get("ok", False):
            return False, "skipped", "model_unavailable"
        return True, None, None

    def _execute_off_path(
        self,
        sample: ShadowSample,
        assignment: Assignment,
        handle: ShadowHandle,
        cancel_event: threading.Event,
        condition: threading.Condition,
    ) -> None:
        spec = self._spec
        treatment = self._treatment
        budget = self._budget
        assert spec is not None and treatment is not None and budget is not None
        allocation_key = assignment.allocation_key or sample.sample_id
        sample_key = (spec.experiment_id, sample.sample_id)
        deadline = time.monotonic() + self._bounds.timeout_seconds
        reserved = True

        try:
            if treatment.model is not None:
                ok, fail_status, fail_reason = self._check_model_available(
                    treatment.model, condition, cancel_event, deadline
                )
                if not ok:
                    budget.release(allocation_key, sample.estimated_cost_usd)
                    reserved = False
                    handle._resolve(
                        ShadowOutcome(
                            status=fail_status or "skipped",
                            reason=fail_reason or "model_unavailable",
                        )
                    )
                    return

            ctx = ShadowExecutionContext(
                experiment_id=spec.experiment_id,
                sample_id=sample.sample_id,
                artifact=treatment.artifact,
                cancel_event=cancel_event,
            )

            base_payload: dict[str, Any] | None = None
            base_truncated = False
            if self._baseline is not None:
                base_ctx = ShadowExecutionContext(
                    experiment_id=spec.experiment_id,
                    sample_id=sample.sample_id,
                    artifact=self._baseline.artifact,
                    cancel_event=cancel_event,
                )
                base_res, base_status, base_err = self._run_bounded(
                    self._baseline, sample, base_ctx, condition, deadline
                )
                if base_res is not None:
                    base_payload, base_truncated = _measure_arm(
                        self._baseline.artifact.name, base_res, self._bounds.max_text_bytes
                    )
                elif base_status in ("interrupted", "timed_out"):
                    budget.release(allocation_key, sample.estimated_cost_usd)
                    reserved = False
                    handle._resolve(ShadowOutcome(status=base_status, reason=base_err or base_status))
                    return

            t0 = time.monotonic()
            treat_res, treat_status, treat_err = self._run_bounded(
                treatment, sample, ctx, condition, deadline
            )
            duration_ms = (time.monotonic() - t0) * 1000.0

            if treat_status is not None or treat_res is None:
                if treat_status == "skipped" and treat_err == "model_unavailable":
                    budget.release(allocation_key, sample.estimated_cost_usd)
                    reserved = False
                    handle._resolve(ShadowOutcome(status="skipped", reason="model_unavailable"))
                    return
                handle._resolve(
                    ShadowOutcome(
                        status=treat_status or "error",
                        reason=treat_err if treat_status != "error" else "candidate_error",
                        candidate_ran=True,
                        error=treat_err if treat_status == "error" else None,
                    )
                )
                return

            budget.settle_cost(sample.estimated_cost_usd, treat_res.cost_usd)
            treat_payload, treat_truncated = _measure_arm(
                treatment.artifact.name, treat_res, self._bounds.max_text_bytes, duration_ms=duration_ms
            )

            clean_sample_id, sid_cut = _redact_text(sample.sample_id, min(self._bounds.max_text_bytes, 256))
            clean_alloc_key, ak_cut = _redact_text(allocation_key, min(self._bounds.max_text_bytes, 256))
            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "experiment_id": spec.experiment_id,
                "spec_sha256": spec.spec_digest(),
                "sample_id": clean_sample_id,
                "allocation_key": clean_alloc_key,
                "source": sample.source,
                "baseline_artifact": spec.baseline.to_dict(),
                "treatment_artifact": spec.treatment.to_dict(),
                "baseline": base_payload,
                "treatment": treat_payload,
                "comparison": _compare_arms(base_payload, treat_payload),
                "truncated": base_truncated or treat_truncated or sid_cut or ak_cut,
                "produced_delivery": False,
                "interpretation": INTERPRETATION,
            }
            bounded_record, _ = _bound_record(record, self._bounds.max_record_bytes)

            try:
                write_res = self._store.write(bounded_record)
            except Exception:
                write_res = StoreWriteResult(stored=False, reason="storage_full", bytes_written=0)

            if not write_res.stored:
                handle._resolve(
                    ShadowOutcome(
                        status="storage_full",
                        reason=write_res.reason,
                        candidate_ran=True,
                        stored=False,
                        record=bounded_record,
                    )
                )
                return

            handle._resolve(
                ShadowOutcome(
                    status="recorded",
                    reason="recorded",
                    candidate_ran=True,
                    stored=True,
                    record=bounded_record,
                )
            )
        except Exception as exc:
            if reserved:
                budget.release(allocation_key, sample.estimated_cost_usd)
            clean_err, _ = _redact_text(f"{type(exc).__name__}: {exc}", self._bounds.max_text_bytes)
            handle._resolve(ShadowOutcome(status="error", reason="shadow_error", error=clean_err))
        finally:
            with self._lock:
                self._inflight = max(0, self._inflight - 1)
                self._active_handles.discard(handle)
                if not handle.done():
                    self._seen_samples.discard(sample_key)

    def submit(self, sample: ShadowSample) -> ShadowHandle:
        """Schedule an opt-in shadow comparison off the dispatch path without blocking."""
        assignment, skip_reason = self._preflight(sample)
        if skip_reason is not None or assignment is None:
            return ShadowHandle.resolved(ShadowOutcome(status="skipped", reason=skip_reason or "skipped"))

        spec = self._spec
        budget = self._budget
        assert spec is not None and budget is not None
        allocation_key = assignment.allocation_key or sample.sample_id
        sample_key = (spec.experiment_id, sample.sample_id)
        now = sample.timestamp or self._clock()

        cancel_event = threading.Event()
        condition = threading.Condition()
        handle = ShadowHandle(cancel_event=cancel_event, condition=condition)

        with self._lock:
            if self._closed:
                return ShadowHandle.resolved(ShadowOutcome(status="skipped", reason="runner_closed"))
            if sample_key in self._seen_samples:
                return ShadowHandle.resolved(ShadowOutcome(status="skipped", reason="duplicate_sample"))
            if self._inflight >= self._bounds.max_inflight:
                return ShadowHandle.resolved(ShadowOutcome(status="skipped", reason="shadow_queue_full"))
            exhausted = budget.try_reserve(allocation_key, sample.estimated_cost_usd, now)
            if exhausted is not None:
                return ShadowHandle.resolved(ShadowOutcome(status="skipped", reason=exhausted))
            self._seen_samples.add(sample_key)
            self._inflight += 1
            self._active_handles.add(handle)

        thread = threading.Thread(
            target=self._execute_off_path,
            args=(sample, assignment, handle, cancel_event, condition),
            daemon=True,
        )
        thread.start()
        return handle

    def select_worker(
        self,
        sample: ShadowSample,
        baseline_selector: Callable[[ShadowSample], T],
        *,
        deliver: Callable[[T], Any] | None = None,
    ) -> WorkerSelectionResult[T]:
        """Run baseline worker selection unconditionally and trigger shadow comparison off-path."""
        decision = baseline_selector(sample)
        delivered = False
        delivery_skipped_reason: str | None = None

        if deliver is not None:
            if sample.source == "recorded" or sample.replayed:
                delivery_skipped_reason = "replayed_work"
            else:
                key = sample.delivery_key or sample.sample_id
                should_deliver = False
                with self._lock:
                    if key in self._delivered_keys:
                        delivery_skipped_reason = "duplicate_delivery"
                    else:
                        self._delivered_keys.add(key)
                        should_deliver = True
                if should_deliver:
                    deliver(decision)
                    delivered = True

        try:
            shadow_handle = self.submit(sample)
        except Exception as exc:
            clean_err, _ = _redact_text(f"{type(exc).__name__}: {exc}", self._bounds.max_text_bytes)
            shadow_handle = ShadowHandle.resolved(
                ShadowOutcome(status="error", reason="shadow_submit_error", error=clean_err)
            )

        return WorkerSelectionResult(
            decision=decision,
            active_artifact=self._spec.baseline if self._spec is not None else None,
            shadow=shadow_handle,
            delivered=delivered,
            delivery_skipped_reason=delivery_skipped_reason,
        )

    def flush(self, timeout: float | None = None) -> tuple[ShadowOutcome, ...]:
        with self._lock:
            handles = list(self._active_handles)
        deadline = None if timeout is None else time.monotonic() + timeout
        outcomes: list[ShadowOutcome] = []
        for handle in handles:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            outcomes.append(handle.result(timeout=remaining))
        return tuple(outcomes)

    def close(self, *, cancel_pending: bool = False) -> None:
        with self._lock:
            self._closed = True
            handles = list(self._active_handles)
        if cancel_pending:
            for handle in handles:
                handle.cancel()
        for handle in handles:
            if not handle.done():
                try:
                    handle.result(timeout=self._bounds.timeout_seconds + 0.5)
                except TimeoutError:
                    handle.cancel()

    def budget_snapshot(self) -> dict[str, Any] | None:
        return None if self._budget is None else self._budget.snapshot()
