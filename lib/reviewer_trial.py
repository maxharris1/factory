from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Literal

from lib.eval_prompt_cost import ProviderUsage
from lib.eval_review_inputs import Challenger, FrozenCase, ReviewCandidate, freeze_review_inputs
from lib.experiment_shadow import (
    ModelDescriptor,
    ShadowBounds,
    ShadowBudgetTracker,
    ShadowHandle,
    ShadowInterruptedError,
    ShadowOutcome,
)
from lib.experiment_spec import (
    AssignmentSubject,
    ExperimentSpec,
    ExperimentSpecError,
    allocation_key_for,
    assign_experiment,
)
from lib.review_calibration import VERDICTS

_PILOT_SLOT = threading.BoundedSemaphore(1)


@dataclass(frozen=True)
class ReviewRequest:
    payload: str
    model_id: str
    max_cost_usd: float
    cancel_event: threading.Event


@dataclass(frozen=True)
class Assessment:
    model_id: str
    verdict: Literal["approve", "block"]
    cost_usd: float | None = None
    usage: ProviderUsage | None = None


@dataclass(frozen=True)
class ReviewAdapter:
    """Trusted bridge to an isolated worker. Only payload goes into the review prompt.

    The reviewed bridge must enforce the cost ceiling, propagate cancellation
    and return only after the worker exits. It runs in process.
    """

    harness: Literal["claude", "codex"]
    model: ModelDescriptor
    review: Callable[[ReviewRequest], Assessment]
    max_cost_usd: float | None = None
    reviewed: bool = False
    isolated: bool = False


def _valid_cost(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _assessment(
    case: FrozenCase, adapter: ReviewAdapter, answer: Assessment, elapsed_ms: float,
) -> ShadowOutcome:
    if not isinstance(answer, Assessment) or answer.model_id != adapter.model.model_id or answer.verdict not in VERDICTS:
        raise ValueError("unexpected review model or verdict")
    if answer.usage is not None and type(answer.usage) is not ProviderUsage:
        raise ValueError("invalid provider usage")
    usage = asdict(answer.usage) if answer.usage is not None else None
    known = [v for v in (usage or {}).values() if v is not None]
    if any(type(v) is not int or v < 0 for v in known):
        raise ValueError("invalid token count")
    coverage = "missing"
    if usage and known:
        coverage = "complete" if len(known) == len(usage) else "partial"
    return ShadowOutcome("recorded", "recorded", candidate_ran=True, record={
        "case_id": case.case_id,
        "input_sha256": case.input_sha256,
        "as_of": case.as_of,
        "harness": adapter.harness,
        "model_id": answer.model_id,
        "verdict": answer.verdict,
        "elapsed_ms": elapsed_ms,
        "cost_usd": answer.cost_usd,
        "usage": usage,
        "usage_coverage": coverage,
    })


class ReviewerTrial:
    def __init__(
        self, spec: ExperimentSpec | None = None, adapter: ReviewAdapter | None = None, *,
        bounds: ShadowBounds = ShadowBounds(max_inflight=1),
        calibration: Iterable[AssignmentSubject] = (),
    ) -> None:
        self._adapter = adapter
        self._spec: ExperimentSpec | None = None
        if spec is not None and spec.mode == "shadow":
            rule = spec.sample_rule
            self._spec = replace(spec, sample_rule=replace(rule, sample_rate=min(0.20, rule.sample_rate)))
            self._cohort = replace(spec, sample_rule=replace(rule, sample_rate=1.0))
            self._calibration = {allocation_key_for(spec.allocation_unit, subject) for subject in calibration}
            self._budget = ShadowBudgetTracker(spec)
        self._timeout = bounds.timeout_seconds
        self._condition = threading.Condition()
        self._worker: threading.Thread | None = None
        self._closed = False
        self._seen: set[str] = set()
        self._counts = dict(eligible=0, selected=0, attempted=0, completed=0, skipped=0, incomplete=0)

    def counts(self) -> dict[str, int]:
        with self._condition:
            return self._counts.copy()

    def _skip(self, reason: str) -> ShadowHandle:
        with self._condition:
            self._counts["skipped"] += 1
        return ShadowHandle.resolved(ShadowOutcome("skipped", reason))

    def submit(
        self, candidate: ReviewCandidate, *, primary_harness: Literal["claude", "codex"],
        spare_capacity: bool = False, private: bool = False,
    ) -> ShadowHandle:
        spec, adapter = self._spec, self._adapter
        if spec is None:
            return self._skip("experiment_off")
        if private:
            return self._skip("private_data_excluded")
        if candidate.subject.opted_in is not True:
            return self._skip("not_opted_in")
        if adapter is None or adapter.reviewed is not True or adapter.isolated is not True:
            return self._skip("isolation_required")
        if {primary_harness, adapter.harness} != {"claude", "codex"}:
            return self._skip("same_reviewer")
        model = adapter.model
        if model.paid:
            return self._skip("paid_provider_disabled")
        if model.available is not True or not model.model_id.strip():
            return self._skip("model_unavailable")
        try:
            frozen = freeze_review_inputs(
                self._cohort, [candidate], challengers={adapter.harness: Challenger(model.model_id)},
            )
        except ExperimentSpecError:
            return self._skip("invalid_subject")
        if frozen.excluded:
            return self._skip(frozen.excluded[0].reason)
        case, = frozen.cases
        challenger = next(c for c in case.challengers if c.harness == adapter.harness)
        if challenger.status != "eligible" or not challenger.payload:
            return self._skip(challenger.status)

        assignment = assign_experiment(spec, candidate.subject)
        key = assignment.allocation_key
        if key in self._calibration:
            return self._skip("calibration")
        with self._condition:
            if self._closed:
                return self._skip("runner_closed")
            if case.case_id in self._seen:
                return self._skip("duplicate_case")
            self._seen.add(case.case_id)
            self._counts["eligible"] += 1
            if not assignment.assigned:
                return self._skip(assignment.reason)
            self._counts["selected"] += 1
            if spare_capacity is not True:
                return self._skip("no_spare_capacity")
            ceiling = adapter.max_cost_usd
            if spec.limits.max_budget_usd is None or not _valid_cost(ceiling) or not ceiling:
                return self._skip("missing_budget")
            assert key is not None
            if not _PILOT_SLOT.acquire(blocking=False):
                return self._skip("shadow_queue_full")
            exhausted = self._budget.try_reserve(key, ceiling, datetime.now(timezone.utc))
            if exhausted:
                _PILOT_SLOT.release()
                return self._skip(exhausted)

            request = ReviewRequest(challenger.payload, model.model_id, ceiling, threading.Event())
            handle = ShadowHandle(cancel_event=request.cancel_event, condition=self._condition)
            worker = threading.Thread(
                target=self._execute, args=(case, adapter, request, handle), daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                self._budget.release(key, ceiling)
                _PILOT_SLOT.release()
                return self._skip("worker_unavailable")
            self._worker = worker
            self._counts["attempted"] += 1
            return handle

    def _execute(
        self, case: FrozenCase, adapter: ReviewAdapter, request: ReviewRequest, handle: ShadowHandle,
    ) -> None:
        started = time.monotonic()
        deadline = started + self._timeout

        def finish(outcome: ShadowOutcome) -> None:
            if handle.done():
                return
            if time.monotonic() >= deadline or outcome.status == "timed_out":
                request.cancel_event.set()
                outcome = ShadowOutcome("timed_out", "timeout", candidate_ran=True)
            elif request.cancel_event.is_set():
                outcome = ShadowOutcome("interrupted", "cancelled", candidate_ran=True)
            if outcome.record is None:
                self._counts["incomplete"] += 1
            else:
                cost = outcome.record["cost_usd"]
                if cost is not None:
                    self._budget.settle_cost(request.max_cost_usd, cost)
                self._counts["completed"] += 1
            handle._resolve(outcome)
            self._condition.notify_all()

        def watch() -> None:
            with self._condition:
                self._condition.wait_for(
                    lambda: handle.done() or request.cancel_event.is_set(), timeout=deadline - time.monotonic(),
                )
                finish(ShadowOutcome("interrupted", "cancelled", candidate_ran=True))

        outcome = ShadowOutcome("interrupted", "interrupted", candidate_ran=True)
        try:
            threading.Thread(target=watch, daemon=True).start()
            if request.cancel_event.is_set() or time.monotonic() >= deadline:
                return
            answer = adapter.review(request)
            elapsed = (time.monotonic() - started) * 1000
            if answer.cost_usd is not None:
                if not _valid_cost(answer.cost_usd):
                    raise ValueError("invalid cost")
                if answer.cost_usd > request.max_cost_usd:
                    with self._condition:
                        self._closed = True
                    raise ValueError("adapter exceeded its ceiling")
            outcome = _assessment(case, adapter, answer, elapsed)
        except TimeoutError:
            outcome = ShadowOutcome("timed_out", "timeout", candidate_ran=True)
        except (ShadowInterruptedError, InterruptedError):
            request.cancel_event.set()
        except Exception:
            outcome = ShadowOutcome("error", "candidate_error", candidate_ran=True)
        finally:
            with self._condition:
                _PILOT_SLOT.release()
                finish(outcome)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            worker = self._worker
        if worker:
            worker.join(timeout=self._timeout)
