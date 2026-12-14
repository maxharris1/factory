from __future__ import annotations

import errno
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from lib.experiment_shadow import (
    DeliveryForbiddenError,
    InitResult,
    ModelDescriptor,
    ModelUnavailableError,
    ShadowBounds,
    ShadowComparisonStore,
    ShadowError,
    ShadowExecutionContext,
    ShadowInterruptedError,
    ShadowRunner,
    ShadowSample,
    ShadowSource,
    VariantRunner,
)
from lib.experiment_spec import (
    AssignmentSubject,
    ExperimentSpec,
    VersionedArtifact,
    assign_experiment,
    parse_experiment_spec,
)
from tests.test_experiment_spec import _valid_mapping


def _spec(
    *,
    mode: str = "shadow",
    max_shadow_samples: int | None = 10,
    max_budget_usd: float | None = 25.0,
    max_units: int = 40,
    max_duration_days: int = 14,
    require_opt_in: bool = False,
    treatment_share: float = 0.5,
    sample_rate: float = 1.0,
) -> ExperimentSpec:
    mapping = _valid_mapping(mode=mode)
    mapping["eligibility"] = {
        "include_repos": ["maxharris1/factory"],
        "exclude_repos": ["maxharris1/prod-critical"],
        "risks": ["low"],
        "ticket_types": ["feature", "bug-fix"],
        "harnesses": ["claude", "codex", "gemini"],
        "roles": ["builder"],
        "require_opt_in": require_opt_in,
    }
    mapping["sample_rule"] = {
        "sample_rate": sample_rate,
        "treatment_share": treatment_share,
        "salt": "shadow-test-salt",
        "min_units_per_arm": 1,
    }
    mapping["limits"] = {
        "max_units": max_units,
        "max_duration_days": max_duration_days,
        "max_budget_usd": max_budget_usd,
        "max_shadow_samples": max_shadow_samples,
    }
    return parse_experiment_spec(mapping)


def _treatment_subjects(spec: ExperimentSpec, count: int, *, opted_in: bool = True) -> list[AssignmentSubject]:
    found: list[AssignmentSubject] = []
    idx = 0
    while len(found) < count:
        idx += 1
        subject = AssignmentSubject(
            repo="maxharris1/factory",
            ticket_id=str(5000 + idx),
            initiative_id=f"init-shadow-{idx}",
            risk="low",
            ticket_type="feature",
            harness="gemini",
            role="builder",
            opted_in=opted_in,
        )
        probe_spec = spec if spec.mode == "shadow" else _spec(
            mode="shadow",
            require_opt_in=spec.eligibility.require_opt_in,
            treatment_share=spec.sample_rule.treatment_share,
            sample_rate=spec.sample_rule.sample_rate,
        )
        assignment = assign_experiment(probe_spec, subject)
        if assignment.assigned and assignment.candidate_artifact is not None:
            found.append(subject)
    return found


def _baseline_subject(spec: ExperimentSpec, *, opted_in: bool = True) -> AssignmentSubject:
    idx = 0
    while True:
        idx += 1
        subject = AssignmentSubject(
            repo="maxharris1/factory",
            ticket_id=str(7000 + idx),
            initiative_id=f"init-ctrl-{idx}",
            risk="low",
            ticket_type="feature",
            harness="gemini",
            role="builder",
            opted_in=opted_in,
        )
        assignment = assign_experiment(spec, subject)
        if assignment.assigned and assignment.candidate_artifact is None:
            return subject


def _sample(
    subject: AssignmentSubject,
    *,
    sample_id: str | None = None,
    source: ShadowSource = "live",
    private: bool = False,
    delivery_key: str | None = None,
    replayed: bool = False,
    estimated_cost_usd: float = 0.0,
    payload: dict[str, Any] | None = None,
) -> ShadowSample:
    return ShadowSample(
        sample_id=sample_id or f"{subject.repo}#{subject.ticket_id}",
        subject=subject,
        source=source,
        payload=payload or {"ticket": f"Implement #{subject.ticket_id}"},
        private=private,
        delivery_key=delivery_key,
        replayed=replayed,
        estimated_cost_usd=estimated_cost_usd,
    )


def test_default_off_performs_no_candidate_work_and_preserves_baseline_selection():
    spec = parse_experiment_spec(_valid_mapping())
    assert spec.mode == "off"

    calls: list[str] = []
    store = ShadowComparisonStore()
    baseline = VariantRunner(
        spec.baseline,
        lambda s, ctx: calls.append(f"baseline:{s.sample_id}") or InitResult(prompt="base"),
    )
    treatment = VariantRunner(
        spec.treatment,
        lambda s, ctx: calls.append(f"treatment:{s.sample_id}") or InitResult(prompt="treat"),
    )
    subject = _treatment_subjects(_spec(mode="shadow"), 1)[0]
    sample = _sample(subject, source="recorded")
    deliveries: list[str] = []

    with ShadowRunner(spec=spec, baseline=baseline, treatment=treatment, store=store) as runner:
        selected = runner.select_worker(
            sample,
            lambda s: f"worker:{s.subject.harness}",
            deliver=deliveries.append,
        )
        outcome = selected.shadow.result(timeout=2.0)

    assert selected.decision == "worker:gemini"
    assert selected.active_artifact == spec.baseline
    assert outcome.status == "skipped"
    assert outcome.reason == "experiment_off"
    assert outcome.candidate_ran is False
    assert calls == []
    assert store.records() == ()
    assert deliveries == []


def test_enabled_sample_records_bounded_redacted_comparison_and_skips_after_budget():
    spec = _spec(mode="shadow", max_shadow_samples=2, max_budget_usd=1.0)
    subjects = _treatment_subjects(spec, 4, opted_in=True)
    gh_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    api_key = "sk-" + "Z9y8X7w6V5u4T3s2R1q0P9o8"
    pem_block = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n-----END PRIVATE KEY-----"
    secret_url = "https://alice:hunter2@internal.example.com/api?token=abc123456789"
    email = "owner@private-corp.example"

    treatment_calls: list[str] = []
    bounds = ShadowBounds(max_text_bytes=160, max_record_bytes=2048, max_store_records=20, max_store_bytes=65536)
    store = ShadowComparisonStore(max_records=bounds.max_store_records, max_total_bytes=bounds.max_store_bytes)

    def run_baseline(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        return InitResult(
            prompt=f"# Baseline {sample.sample_id}\n## Rules\nKeep baseline.\n",
            summary="Baseline initialized cleanly.",
        )

    def run_treatment(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        treatment_calls.append(sample.sample_id)
        huge = "X" * 4000
        return InitResult(
            prompt=(
                f"# Candidate {sample.sample_id}\n"
                f"Authorization: Bearer {api_key}\n"
                f"token={gh_token}\n"
                f"{secret_url} {email}\n"
                f"{pem_block}\n"
                f"{huge}\n"
            ),
            summary=f"Used {gh_token} and {email} with payload {huge}",
            metadata={"endpoint": secret_url, "blob": huge, "api_key": api_key},
            cost_usd=0.5,
            model_id="local-shadow-model",
        )

    baseline = VariantRunner(spec.baseline, run_baseline)
    treatment = VariantRunner(
        spec.treatment,
        run_treatment,
        model=ModelDescriptor(model_id="local-shadow-model", provider="local", available=True, paid=False),
    )

    with ShadowRunner(spec=spec, baseline=baseline, treatment=treatment, store=store, bounds=bounds) as runner:
        handles = [runner.submit(_sample(subj, source="live", estimated_cost_usd=0.5)) for subj in subjects]
        outcomes = [handle.result(timeout=3.0) for handle in handles]

    assert [o.status for o in outcomes[:2]] == ["recorded", "recorded"]
    assert all(o.stored is True and o.candidate_ran is True for o in outcomes[:2])
    assert [o.status for o in outcomes[2:]] == ["skipped", "skipped"]
    assert all(o.candidate_ran is False for o in outcomes[2:])
    assert all(o.reason.startswith("budget_exhausted:") for o in outcomes[2:])
    assert len(treatment_calls) == 2

    records = store.records()
    assert len(records) == 2
    for record in records:
        encoded = json.dumps(record, sort_keys=True).encode("utf-8")
        assert len(encoded) <= bounds.max_record_bytes
        raw = encoded.decode("utf-8")
        for leaked in (gh_token, api_key, "hunter2", "MIIEvQIBADAN", email, "internal.example.com"):
            assert leaked not in raw
        assert record["truncated"] is True
        assert record["produced_delivery"] is False
        assert record["experiment_id"] == spec.experiment_id
        assert record["spec_sha256"] == spec.spec_digest()
        assert record["treatment"]["prompt_bytes"]["total_bytes"] > bounds.max_text_bytes
        assert len(record["treatment"]["summary"].encode("utf-8")) <= bounds.max_text_bytes
        assert len(record["treatment"]["preview"].encode("utf-8")) <= bounds.max_text_bytes


def test_budget_exhaustion_enforces_sample_count_usd_units_and_duration():
    zero_samples = _spec(mode="shadow", max_shadow_samples=0)
    subj = _treatment_subjects(zero_samples, 1)[0]
    called = False

    def should_not_run(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        nonlocal called
        called = True
        return InitResult(prompt="x")

    with ShadowRunner(
        spec=zero_samples,
        baseline=VariantRunner(zero_samples.baseline, should_not_run),
        treatment=VariantRunner(zero_samples.treatment, should_not_run),
    ) as runner:
        out = runner.submit(_sample(subj, source="recorded")).result(timeout=2.0)
    assert out.status == "skipped" and out.reason == "budget_exhausted:max_shadow_samples"
    assert called is False

    usd_spec = _spec(mode="shadow", max_shadow_samples=10, max_budget_usd=0.40)
    s1, s2 = _treatment_subjects(usd_spec, 2)
    with ShadowRunner(
        spec=usd_spec,
        treatment=VariantRunner(usd_spec.treatment, lambda s, ctx: InitResult(prompt="ok", cost_usd=0.30)),
    ) as runner:
        o1 = runner.submit(_sample(s1, source="recorded", estimated_cost_usd=0.30)).result(timeout=2.0)
        o2 = runner.submit(_sample(s2, source="recorded", estimated_cost_usd=0.20)).result(timeout=2.0)
    assert o1.status == "recorded"
    assert o2.status == "skipped" and o2.reason == "budget_exhausted:max_budget_usd"

    now = [datetime(2026, 12, 1, tzinfo=timezone.utc)]
    dur_spec = _spec(mode="shadow", max_duration_days=2)
    d1, d2 = _treatment_subjects(dur_spec, 2)
    with ShadowRunner(
        spec=dur_spec,
        treatment=VariantRunner(dur_spec.treatment, lambda s, ctx: InitResult(prompt="ok")),
        clock=lambda: now[0],
    ) as runner:
        first = runner.submit(_sample(d1, source="recorded")).result(timeout=2.0)
        now[0] = now[0] + timedelta(days=3)
        second = runner.submit(_sample(d2, source="recorded")).result(timeout=2.0)
    assert first.status == "recorded"
    assert second.status == "skipped" and second.reason == "budget_exhausted:max_duration_days"

    unit_spec = _spec(mode="shadow", max_units=2, max_shadow_samples=10)
    u1, u2, u3 = _treatment_subjects(unit_spec, 3)
    with ShadowRunner(
        spec=unit_spec,
        treatment=VariantRunner(unit_spec.treatment, lambda s, ctx: InitResult(prompt="ok")),
    ) as runner:
        r1 = runner.submit(_sample(u1, sample_id="u1-a", source="recorded")).result(timeout=2.0)
        r1b = runner.submit(_sample(u1, sample_id="u1-b", source="recorded")).result(timeout=2.0)
        r2 = runner.submit(_sample(u2, sample_id="u2-a", source="recorded")).result(timeout=2.0)
        r3 = runner.submit(_sample(u3, sample_id="u3-a", source="recorded")).result(timeout=2.0)
    assert [r1.status, r1b.status, r2.status] == ["recorded", "recorded", "recorded"]
    assert r3.status == "skipped" and r3.reason == "budget_exhausted:max_units"


def test_opt_in_private_data_paid_providers_and_baseline_arm_are_respected():
    spec = _spec(mode="shadow")
    treatment_subj = _treatment_subjects(spec, 1, opted_in=False)[0]
    opted_in_subj = _treatment_subjects(spec, 1, opted_in=True)[0]
    control_subj = _baseline_subject(spec, opted_in=True)

    calls: list[str] = []
    paid_variant = VariantRunner(
        spec.treatment,
        lambda s, ctx: calls.append(s.sample_id) or InitResult(prompt="paid"),
        model=ModelDescriptor(model_id="paid-model", provider="external", available=True, paid=True),
    )
    free_variant = VariantRunner(
        spec.treatment,
        lambda s, ctx: calls.append(s.sample_id) or InitResult(prompt="free"),
        model=ModelDescriptor(model_id="local-model", provider="local", available=True, paid=False),
    )

    with ShadowRunner(spec=spec, treatment=free_variant) as runner:
        not_opted_live = runner.submit(_sample(treatment_subj, sample_id="s-live-no-opt", source="live")).result(timeout=2.0)
        private_sample = runner.submit(
            _sample(opted_in_subj, sample_id="s-private", source="live", private=True)
        ).result(timeout=2.0)
        control_arm = runner.submit(_sample(control_subj, sample_id="s-control", source="live")).result(timeout=2.0)
        recorded_ok = runner.submit(_sample(treatment_subj, sample_id="s-recorded", source="recorded")).result(timeout=2.0)

    assert not_opted_live.status == "skipped" and not_opted_live.reason == "not_opted_in"
    assert private_sample.status == "skipped" and private_sample.reason == "private_data_excluded"
    assert control_arm.status == "skipped" and control_arm.reason == "shadow_baseline"
    assert recorded_ok.status == "recorded" and recorded_ok.candidate_ran is True
    assert calls == ["s-recorded"]

    with ShadowRunner(spec=spec, treatment=paid_variant) as runner:
        paid_out = runner.submit(_sample(opted_in_subj, sample_id="s-paid", source="live")).result(timeout=2.0)
    assert paid_out.status == "skipped" and paid_out.reason == "paid_provider_disabled"
    assert calls == ["s-recorded"]


def test_interrupted_and_slow_comparisons_do_not_delay_or_change_worker_selection():
    spec = _spec(mode="shadow")
    s1, s2 = _treatment_subjects(spec, 2, opted_in=True)
    started = threading.Event()
    release = threading.Event()

    def slow_candidate(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        started.set()
        release.wait(timeout=5.0)
        if ctx.is_cancelled():
            raise ShadowInterruptedError("cancelled")
        return InitResult(prompt="too late")

    def raising_interrupted(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        raise ShadowInterruptedError("worker interrupted mid-init")

    bounds = ShadowBounds(timeout_seconds=0.08)

    try:
        with ShadowRunner(
            spec=spec,
            treatment=VariantRunner(spec.treatment, slow_candidate),
            bounds=bounds,
        ) as runner:
            t0 = time.monotonic()
            selection = runner.select_worker(_sample(s1, source="live"), lambda s: ("gemini", s.sample_id))
            elapsed = time.monotonic() - t0

            assert selection.decision == ("gemini", f"{s1.repo}#{s1.ticket_id}")
            assert selection.active_artifact == spec.baseline
            assert elapsed < 0.05

            assert started.wait(timeout=1.0)
            selection.shadow.cancel()
            outcome = selection.shadow.result(timeout=1.0)
            assert outcome.status in ("interrupted", "timed_out")
    finally:
        release.set()

    with ShadowRunner(
        spec=spec,
        treatment=VariantRunner(spec.treatment, raising_interrupted),
        bounds=bounds,
    ) as runner:
        selection = runner.select_worker(_sample(s2, source="live"), lambda s: ("codex", s.sample_id))
        outcome = selection.shadow.result(timeout=2.0)
        assert selection.decision == ("codex", f"{s2.repo}#{s2.ticket_id}")
        assert outcome.status == "interrupted"


def test_full_output_storage_does_not_delay_or_change_worker_selection(tmp_path: Path):
    spec = _spec(mode="shadow")
    s1, s2, s3 = _treatment_subjects(spec, 3, opted_in=True)

    capped_store = ShadowComparisonStore(max_records=1, max_total_bytes=65536)
    with ShadowRunner(
        spec=spec,
        treatment=VariantRunner(spec.treatment, lambda s, ctx: InitResult(prompt="candidate prompt")),
        store=capped_store,
    ) as runner:
        sel1 = runner.select_worker(_sample(s1, source="live"), lambda s: f"base:{s.sample_id}")
        out1 = sel1.shadow.result(timeout=2.0)
        sel2 = runner.select_worker(_sample(s2, source="live"), lambda s: f"base:{s.sample_id}")
        out2 = sel2.shadow.result(timeout=2.0)

    assert sel1.decision == f"base:{s1.repo}#{s1.ticket_id}"
    assert sel2.decision == f"base:{s2.repo}#{s2.ticket_id}"
    assert out1.status == "recorded" and out1.stored is True
    assert out2.status == "storage_full" and out2.stored is False
    assert len(capped_store.records()) == 1
    assert capped_store.dropped_count == 1

    class EnospcStore(ShadowComparisonStore):
        def _append_line(self, line: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

    disk_full_store = EnospcStore(path=tmp_path / "shadow.jsonl")
    with ShadowRunner(
        spec=spec,
        treatment=VariantRunner(spec.treatment, lambda s, ctx: InitResult(prompt="candidate prompt")),
        store=disk_full_store,
    ) as runner:
        sel3 = runner.select_worker(_sample(s3, source="live"), lambda s: f"base:{s.sample_id}")
        out3 = sel3.shadow.result(timeout=2.0)

    assert sel3.decision == f"base:{s3.repo}#{s3.ticket_id}"
    assert out3.status == "storage_full" and out3.stored is False
    assert disk_full_store.dropped_count == 1


def test_unavailable_models_do_not_delay_or_change_worker_selection():
    spec = _spec(mode="shadow")
    s1, s2, s3 = _treatment_subjects(spec, 3, opted_in=True)
    calls: list[str] = []

    static_unavail = VariantRunner(
        spec.treatment,
        lambda s, ctx: calls.append(s.sample_id) or InitResult(prompt="never"),
        model=ModelDescriptor(model_id="offline-model", provider="local", available=False, paid=False),
    )
    with ShadowRunner(spec=spec, treatment=static_unavail) as runner:
        sel1 = runner.select_worker(_sample(s1, source="live"), lambda s: "baseline-worker")
        out1 = sel1.shadow.result(timeout=2.0)
    assert sel1.decision == "baseline-worker"
    assert out1.status == "skipped" and out1.reason == "model_unavailable"
    assert calls == []

    probe_done = threading.Event()

    def slow_unavailable_probe(model: ModelDescriptor) -> bool:
        time.sleep(0.06)
        probe_done.set()
        return False

    probed_variant = VariantRunner(
        spec.treatment,
        lambda s, ctx: calls.append(s.sample_id) or InitResult(prompt="never"),
        model=ModelDescriptor(model_id="flaky-model", provider="local", available=True, paid=False),
    )
    with ShadowRunner(spec=spec, treatment=probed_variant, model_available=slow_unavailable_probe) as runner:
        t0 = time.monotonic()
        sel2 = runner.select_worker(_sample(s2, source="live"), lambda s: "baseline-worker")
        elapsed = time.monotonic() - t0
        out2 = sel2.shadow.result(timeout=2.0)
    assert sel2.decision == "baseline-worker"
    assert elapsed < 0.04
    assert probe_done.is_set()
    assert out2.status == "skipped" and out2.reason == "model_unavailable"
    assert calls == []

    def raises_unavailable(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        raise ModelUnavailableError("model daemon unreachable")

    with ShadowRunner(spec=spec, treatment=VariantRunner(spec.treatment, raises_unavailable)) as runner:
        sel3 = runner.select_worker(_sample(s3, source="live"), lambda s: "baseline-worker")
        out3 = sel3.shadow.result(timeout=2.0)
    assert sel3.decision == "baseline-worker"
    assert out3.status == "skipped" and out3.reason == "model_unavailable"


def test_replayed_work_never_produces_a_second_delivery_and_shadow_cannot_deliver():
    spec = _spec(mode="shadow")
    s1, s2 = _treatment_subjects(spec, 2, opted_in=True)
    deliveries: list[str] = []
    candidate_runs: list[str] = []
    store = ShadowComparisonStore()

    def sneaky_candidate(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        candidate_runs.append(sample.sample_id)
        if sample.sample_id == "attempt-delivery":
            ctx.deliver("should fail")
        return InitResult(prompt=f"candidate for {sample.sample_id}")

    with ShadowRunner(
        spec=spec,
        treatment=VariantRunner(spec.treatment, sneaky_candidate),
        store=store,
    ) as runner:
        first_sample = _sample(s1, sample_id="work-1", delivery_key="delivery-1", source="live")
        first = runner.select_worker(first_sample, lambda s: f"deliver:{s.sample_id}", deliver=deliveries.append)
        first_out = first.shadow.result(timeout=2.0)

        replay_same = runner.select_worker(first_sample, lambda s: f"deliver:{s.sample_id}", deliver=deliveries.append)
        replay_same_out = replay_same.shadow.result(timeout=2.0)

        recorded_sample = _sample(s2, sample_id="recorded-1", delivery_key="delivery-2", source="recorded")
        recorded_sel = runner.select_worker(recorded_sample, lambda s: f"deliver:{s.sample_id}", deliver=deliveries.append)
        recorded_out = recorded_sel.shadow.result(timeout=2.0)

        sneaky_sample = _sample(s2, sample_id="attempt-delivery", source="recorded")
        sneaky_out = runner.submit(sneaky_sample).result(timeout=2.0)

    assert deliveries == ["deliver:work-1"]
    assert first.delivered is True
    assert first_out.status == "recorded"
    assert replay_same.delivered is False
    assert replay_same.delivery_skipped_reason == "duplicate_delivery"
    assert replay_same_out.status == "skipped"
    assert replay_same_out.reason == "duplicate_sample"
    assert recorded_sel.delivered is False
    assert recorded_sel.delivery_skipped_reason == "replayed_work"
    assert recorded_out.status == "recorded"
    assert sneaky_out.status == "error"
    assert "DeliveryForbiddenError" in (sneaky_out.error or "")
    assert candidate_runs == ["work-1", "recorded-1", "attempt-delivery"]


def test_store_persists_valid_redacted_jsonl_and_rejects_unpinned_variants(tmp_path: Path):
    spec = _spec(mode="shadow")
    wrong = VersionedArtifact(name=spec.treatment.name, version="v9.9.9")
    with pytest.raises(ShadowError, match="treatment"):
        ShadowRunner(spec=spec, treatment=VariantRunner(wrong, lambda s, ctx: InitResult(prompt="x")))

    out_file = tmp_path / "comparisons.jsonl"
    store = ShadowComparisonStore(path=out_file, max_records=10, max_total_bytes=65536)
    subj = _treatment_subjects(spec, 1, opted_in=True)[0]
    with ShadowRunner(
        spec=spec,
        baseline=VariantRunner(spec.baseline, lambda s, ctx: InitResult(prompt="baseline prompt")),
        treatment=VariantRunner(spec.treatment, lambda s, ctx: InitResult(prompt="shorter")),
        store=store,
    ) as runner:
        outcome = runner.submit(_sample(subj, source="recorded")).result(timeout=2.0)

    assert outcome.status == "recorded" and outcome.stored is True
    lines = out_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["comparison"]["prompt_bytes_delta"] == len("shorter") - len("baseline prompt")
    assert parsed["produced_delivery"] is False


def test_timeout_inflight_cap_and_non_shadow_modes_never_block_or_alter_selection(tmp_path: Path):
    spec = _spec(mode="shadow")
    s1, s2, s3 = _treatment_subjects(spec, 3, opted_in=True)
    started = threading.Event()
    release = threading.Event()

    def hung_candidate(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        started.set()
        release.wait(timeout=5.0)
        return InitResult(prompt="never")

    bounds = ShadowBounds(timeout_seconds=0.06, max_inflight=1)
    try:
        with ShadowRunner(
            spec=spec,
            treatment=VariantRunner(spec.treatment, hung_candidate),
            bounds=bounds,
        ) as runner:
            t0 = time.monotonic()
            sel1 = runner.select_worker(_sample(s1, source="live"), lambda s: "w1")
            assert started.wait(timeout=1.0)
            sel2 = runner.select_worker(_sample(s2, source="live"), lambda s: "w2")
            elapsed = time.monotonic() - t0

            assert sel1.decision == "w1"
            assert sel2.decision == "w2"
            assert elapsed < 0.05
            assert sel2.shadow.result(timeout=1.0).reason == "shadow_queue_full"
            assert sel1.shadow.result(timeout=1.0).status == "timed_out"
    finally:
        release.set()

    called: list[str] = []
    for mode in ("live", "replay"):
        non_shadow = _spec(mode=mode)
        with ShadowRunner(
            spec=non_shadow,
            treatment=VariantRunner(non_shadow.treatment, lambda s, ctx: called.append(mode) or InitResult(prompt="x")),
        ) as runner:
            sel = runner.select_worker(_sample(s3, source="live"), lambda s: f"base-{mode}")
            out = sel.shadow.result(timeout=1.0)
        assert sel.decision == f"base-{mode}"
        assert out.status == "skipped" and out.reason == f"mode_{mode}"
    with ShadowRunner(spec=None) as runner:
        sel = runner.select_worker(_sample(s3, source="live"), lambda s: "base-none")
        assert sel.decision == "base-none"
        assert sel.shadow.result(timeout=1.0).reason == "experiment_off"
    assert called == []


def test_replayed_flag_duplicate_delivery_key_and_error_redaction(tmp_path: Path):
    spec = _spec(mode="shadow", max_shadow_samples=2)
    s1, s2, s3 = _treatment_subjects(spec, 3, opted_in=True)
    secret_token = "ghp_" + "Q1w2E3r4T5y6U7i8O9p0A1s2"
    deliveries: list[str] = []

    def crashing_candidate(sample: ShadowSample, ctx: ShadowExecutionContext) -> InitResult:
        raise RuntimeError(f"boom Authorization: Bearer {secret_token}")

    with ShadowRunner(spec=spec, treatment=VariantRunner(spec.treatment, crashing_candidate)) as runner:
        sel1 = runner.select_worker(
            _sample(s1, sample_id="job-a", delivery_key="shared-key", source="live"),
            lambda s: f"delivered:{s.sample_id}",
            deliver=deliveries.append,
        )
        sel2 = runner.select_worker(
            _sample(s2, sample_id="job-b", delivery_key="shared-key", source="live"),
            lambda s: f"delivered:{s.sample_id}",
            deliver=deliveries.append,
        )
        sel3 = runner.select_worker(
            _sample(s3, sample_id="job-c", delivery_key="fresh-key", source="live", replayed=True),
            lambda s: f"delivered:{s.sample_id}",
            deliver=deliveries.append,
        )
        err_out = sel1.shadow.result(timeout=2.0)

    assert deliveries == ["delivered:job-a"]
    assert sel1.delivered is True
    assert sel2.delivered is False and sel2.delivery_skipped_reason == "duplicate_delivery"
    assert sel3.delivered is False and sel3.delivery_skipped_reason == "replayed_work"
    assert err_out.status == "error"
    assert secret_token not in (err_out.error or "")

    path = tmp_path / "byte_cap.jsonl"
    store = ShadowComparisonStore(path=path, max_records=10, max_total_bytes=1600)
    with ShadowRunner(
        spec=spec,
        treatment=VariantRunner(spec.treatment, lambda s, ctx: InitResult(prompt="ok")),
        store=store,
    ) as runner:
        o1 = runner.submit(_sample(s1, sample_id="b1", source="recorded")).result(timeout=2.0)
        o2 = runner.submit(_sample(s2, sample_id="b2", source="recorded")).result(timeout=2.0)
    assert o1.status == "recorded" and o1.stored is True
    assert o2.status == "storage_full" and o2.stored is False
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["sample_id"] == "b1"
