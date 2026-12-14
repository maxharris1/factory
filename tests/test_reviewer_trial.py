from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest

from lib.eval_prompt_cost import ProviderUsage
from lib.eval_review_inputs import freeze_review_inputs
from lib.experiment_shadow import ModelDescriptor, ShadowBounds
from lib.experiment_spec import assign_experiment
from lib.reviewer_trial import Assessment, ReviewAdapter, ReviewerTrial
from tests.test_eval_review_inputs import CHALLENGERS, EVENTS, LATER, _candidate
from tests.test_experiment_shadow import _spec

SPEC = _spec(sample_rate=0.20)
CASE = _candidate("15", opted_in=True)
NEXT = _candidate("16", opted_in=True)
MODEL = ModelDescriptor("gpt-5")
ANSWER = Assessment("gpt-5", "block", cost_usd=0.25, usage=ProviderUsage(100, 20, 42))


def _adapter(review):
    return ReviewAdapter("codex", MODEL, review, max_cost_usd=0.50, reviewed=True, isolated=True)


def _submit(trial, candidate=CASE, spare=True):
    return trial.submit(candidate, primary_harness="claude", spare_capacity=spare)


def test_frozen_review_is_independent_and_bound_to_the_executed_model():
    case, = freeze_review_inputs(SPEC, [CASE], challengers=CHALLENGERS).cases
    primary = Mock(return_value="approve")
    secondary = Mock(return_value=ANSWER)
    trial = ReviewerTrial(SPEC, _adapter(secondary))
    handle = _submit(trial, replace(CASE, events=EVENTS + LATER))
    assert primary(case.challengers[0].payload) == "approve"
    outcome = handle.result(timeout=2)

    assert outcome.status == "recorded"
    secondary.assert_called_once()
    request, = secondary.call_args.args
    assert request.payload == primary.call_args.args[0] == case.challengers[1].payload
    assert "REQUEST_CHANGES" not in request.payload
    assert request.model_id == MODEL.model_id
    assert request.max_cost_usd == 0.50
    record = outcome.record
    assert record["elapsed_ms"] >= 0
    assert record == {
        "case_id": case.case_id, "input_sha256": case.input_sha256, "as_of": case.as_of,
        "harness": "codex", "model_id": "gpt-5", "verdict": "block",
        "elapsed_ms": record["elapsed_ms"], "cost_usd": 0.25, "usage_coverage": "complete",
        "usage": {"tokens_in": 100, "tokens_cached": 20, "tokens_out": 42},
    }
    assert trial.counts() == dict(eligible=1, selected=1, attempted=1, completed=1, skipped=0, incomplete=0)


@pytest.mark.parametrize(("usage", "coverage"), [(None, "missing"), (ProviderUsage(5, None, 0), "partial")])
def test_unreported_usage_is_distinct_from_zero(usage, coverage):
    trial = ReviewerTrial(SPEC, _adapter(lambda request: replace(ANSWER, usage=usage)))
    record = _submit(trial).result(2).record
    assert record["usage_coverage"] == coverage
    assert record["usage"] == (None if usage is None else {"tokens_in": 5, "tokens_cached": None, "tokens_out": 0})


@pytest.mark.parametrize(("spec", "changes", "reason"), [
    (None, {}, "experiment_off"),
    (_spec(mode="live"), {}, "experiment_off"),
    (_spec(mode="replay"), {}, "experiment_off"),
    (_spec(max_budget_usd=None), {}, "missing_budget"),
    (_spec(max_budget_usd=0), {}, "budget_exhausted:max_budget_usd"),
    (_spec(max_shadow_samples=0), {}, "budget_exhausted:max_shadow_samples"),
    (SPEC, {"max_cost_usd": None}, "missing_budget"),
    (SPEC, {"max_cost_usd": float("nan")}, "missing_budget"),
    (SPEC, {"model": replace(MODEL, available=False)}, "model_unavailable"),
    (SPEC, {"model": ModelDescriptor("gemini-2.5-pro")}, "cross-family-ineligible"),
    (SPEC, {"model": replace(MODEL, paid=True)}, "paid_provider_disabled"),
    (SPEC, {"reviewed": False}, "isolation_required"),
    (SPEC, {"isolated": False}, "isolation_required"),
])
def test_preflight_refuses_launch(spec, changes, reason):
    review = Mock(return_value=ANSWER)
    trial = ReviewerTrial(spec, replace(_adapter(review), **changes))
    outcome = _submit(trial).result(2)
    assert (outcome.status, outcome.reason) == ("skipped", reason)
    review.assert_not_called()
    assert trial.counts()["skipped"] == 1
    assert trial.counts()["attempted"] == trial.counts()["incomplete"] == 0


def test_only_opted_in_frozen_cases_with_a_distinct_reviewer_and_spare_capacity_run():
    review = Mock(return_value=ANSWER)
    trial = ReviewerTrial(SPEC, _adapter(review))
    assert _submit(ReviewerTrial()).result().reason == "experiment_off"
    assert _submit(ReviewerTrial(SPEC)).result().reason == "isolation_required"
    assert _submit(trial, _candidate("15")).result().reason == "not_opted_in"
    assert _submit(trial, replace(CASE, contaminated=True)).result().reason == "contaminated-input"
    assert _submit(trial, replace(CASE, events=())).result().reason == "missing-review"
    assert _submit(trial, replace(CASE, calibration=True)).result().reason == "calibration"
    assert trial.submit(CASE, primary_harness="claude", private=True).result().reason == "private_data_excluded"
    assert trial.submit(CASE, primary_harness="codex", spare_capacity=True).result().reason == "same_reviewer"
    assert trial.submit(NEXT, primary_harness="claude").result().reason == "no_spare_capacity"
    review.assert_not_called()


def test_timeout_cancels_and_late_results_cannot_reopen_the_slot_or_count_as_completed():
    cancelled = Event()
    release = Event()

    def slow(request):
        if request.cancel_event.wait(2):
            cancelled.set()
        release.wait(2)
        return ANSWER

    trial = ReviewerTrial(SPEC, _adapter(slow), bounds=ShadowBounds(timeout_seconds=0.2))
    try:
        handle = _submit(trial)
        assert handle.result(2).status == "timed_out"
        assert cancelled.wait(1)
        assert _submit(trial, NEXT).result(2).reason == "shadow_queue_full"
    finally:
        release.set()
        trial.close()
    assert handle.result().record is None
    assert trial.counts() == dict(eligible=2, selected=2, attempted=1, completed=0, skipped=1, incomplete=1)


@pytest.mark.parametrize("answer", [
    OSError("private diagnostic"), replace(ANSWER, model_id="gemini-2"), replace(ANSWER, verdict="unknown"),
    replace(ANSWER, cost_usd=-1), replace(ANSWER, cost_usd=1), replace(ANSWER, usage=ProviderUsage(-1, 0, 0)),
])
def test_incomplete_attempts_never_publish_an_assessment_or_refund_reserved_cost(answer):
    review = Mock(side_effect=[answer])
    trial = ReviewerTrial(_spec(max_budget_usd=0.5), _adapter(review))
    result = _submit(trial).result(2)
    assert result.status == "error" and result.record is None
    assert "private diagnostic" not in str(result)
    assert _submit(trial, NEXT).result(2).status == "skipped"
    assert trial.counts()["incomplete"] == 1
    review.assert_called_once()


@pytest.mark.parametrize("verdict", ["approve", "block"])
def test_secondary_has_no_checkout_or_delivery_capabilities(monkeypatch, tmp_path, verdict):
    from pathlib import Path

    from lib.dispatch.verdict.t3 import T3Mixin
    from lib.github_actions import GitHubReviewActions
    from lib.queue import SQLiteJobQueue

    checkout = tmp_path / "primary"
    checkout.write_text("unchanged")
    monkeypatch.chdir(tmp_path)
    spies = []
    for owner, name in (
        (Path, "write_text"), (SQLiteJobQueue, "enqueue"), (GitHubReviewActions, "post_issue_comment"),
        (T3Mixin, "_finish_revise"), (GitHubReviewActions, "merge"),
    ):
        spy = Mock()
        monkeypatch.setattr(owner, name, spy)
        spies.append(spy)

    review = Mock(return_value=replace(ANSWER, verdict=verdict))
    trial = ReviewerTrial(SPEC, _adapter(review))
    assert _submit(trial).result(2).record["verdict"] == verdict
    request, = review.call_args.args
    assert set(vars(request)) == {"payload", "model_id", "max_cost_usd", "cancel_event"}
    for name in ("checkout", "dispatch", "publish", "fix", "merge"):
        assert not hasattr(request, name)
    assert checkout.read_text() == "unchanged"
    for spy in spies:
        spy.assert_not_called()


def test_duplicate_and_busy_submissions_cannot_launch_or_consume_the_next_reservation():
    started, release = Event(), Event()

    def review(request):
        started.set()
        release.wait(2)
        return ANSWER

    adapter = _adapter(Mock(side_effect=review))
    trial = ReviewerTrial(_spec(max_budget_usd=0.75), adapter)
    first = _submit(trial)
    try:
        assert started.wait(1)
        assert not first.done()
        assert _submit(trial).result(2).reason == "duplicate_case"
        assert _submit(trial, NEXT).result(2).reason == "shadow_queue_full"
        assert _submit(ReviewerTrial(SPEC, adapter), NEXT).result(2).reason == "shadow_queue_full"
        adapter.review.assert_called_once()
    finally:
        release.set()
    assert first.result(2).status == "recorded"
    assert _submit(trial).result(2).reason == "duplicate_case"
    assert _submit(trial, _candidate("38", opted_in=True)).result(2).status == "recorded"
    assert _submit(trial, _candidate("41", opted_in=True)).result(2).reason == "budget_exhausted:max_budget_usd"
    assert adapter.review.call_count == 2
    assert trial.counts() == dict(eligible=4, selected=4, attempted=2, completed=2, skipped=4, incomplete=0)


def test_single_seeded_sample_before_capacity_and_budget():
    candidates = [_candidate(str(i), opted_in=True) for i in range(10_000)]
    assignments = [assign_experiment(SPEC, c.subject) for c in candidates]
    expected = {i for i, a in enumerate(assignments) if a.assigned}
    double_filtered = sum(a.candidate_artifact is not None for a in assignments)
    assert 1850 < len(expected) < 2150
    assert 850 < double_filtered < 1150

    for share in (0.5, 0.01):
        spec = _spec(sample_rate=0.20, treatment_share=share, max_shadow_samples=1)
        trial = ReviewerTrial(spec, _adapter(lambda request: ANSWER))
        selected = set()
        for i, candidate in enumerate(candidates):
            outcome = _submit(trial, candidate, spare=i % 2 == 0).result(2)
            if outcome.reason != "not_sampled":
                selected.add(i)
        assert selected == expected
        counts = trial.counts()
        assert counts["eligible"] == 10_000
        assert counts["selected"] == len(expected)
        assert counts["attempted"] == counts["completed"] == 1
        print(f"treatment_share={share} double_filtered_at_half={double_filtered} {counts}")


def test_explicit_cancellation_interrupts_the_adapter_and_discards_its_answer():
    started, cancelled = Event(), Event()

    def review(request):
        started.set()
        if request.cancel_event.wait(2):
            cancelled.set()
        return ANSWER

    trial = ReviewerTrial(SPEC, _adapter(review))
    handle = _submit(trial)
    try:
        assert started.wait(1)
        assert handle.cancel()
        assert handle.result(2).status == "interrupted"
        assert cancelled.wait(1)
    finally:
        trial.close()
    assert trial.counts()["incomplete"] == 1
    assert handle.result().record is None


def test_unknown_cost_keeps_the_whole_reservation():
    review = Mock(return_value=replace(ANSWER, cost_usd=None))
    trial = ReviewerTrial(_spec(max_budget_usd=0.50), _adapter(review))
    assert _submit(trial).result(2).record["cost_usd"] is None
    assert _submit(trial, NEXT).result(2).reason == "budget_exhausted:max_budget_usd"
    review.assert_called_once()


def test_worker_start_failure_releases_capacity_and_budget(monkeypatch):
    from threading import Thread

    review = Mock(return_value=ANSWER)
    trial = ReviewerTrial(_spec(max_budget_usd=0.50), _adapter(review))
    with monkeypatch.context() as patch:
        patch.setattr(Thread, "start", Mock(side_effect=RuntimeError("cannot start thread")))
        assert _submit(trial).result(2).status == "skipped"
        review.assert_not_called()
    assert _submit(trial, NEXT).result(2).status == "recorded"
    assert trial.counts()["attempted"] == 1


def test_held_out_trial_excludes_calibration_siblings_before_sampling():
    calibration = _candidate("2", parent_id="15")
    sibling = _candidate("3", parent_id="15", opted_in=True)
    review = Mock(return_value=ANSWER)
    trial = ReviewerTrial(SPEC, _adapter(review), calibration=[calibration.subject])
    assert _submit(trial, sibling).result(2).reason == "calibration"
    assert trial.counts()["eligible"] == 0
    review.assert_not_called()
