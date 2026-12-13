from dataclasses import replace

import pytest

from lib.retry_diagnosis import Attempt, ReviewState, diagnose_retry

HEAD = "a" * 40
METADATA = Attempt(HEAD, "build", 1, "head-mismatch", hypothesis="stale brief")


def test_same_head_metadata_dispute_and_fixture_outage_have_different_owners():
    repeat = diagnose_retry(replace(METADATA, attempt=2), [METADATA])
    assert (repeat.kind, repeat.owner) == ("identical-failure", "builder")
    assert "job" in repeat.next_observation and "handoff" in repeat.next_observation

    outage = replace(METADATA, cause="fixture-unavailable", hypothesis=None)
    interrupted = diagnose_retry(replace(outage, attempt=2), [outage])
    assert (interrupted.kind, interrupted.owner) == ("infrastructure-interruption", "infrastructure")
    assert "fixture" in interrupted.next_observation


def test_new_hypothesis_for_the_same_failure_must_be_new_to_the_whole_history():
    second = replace(METADATA, attempt=2, hypothesis="wrong checkout")
    diagnosis = diagnose_retry(second, [METADATA])
    assert (diagnosis.kind, diagnosis.owner) == ("novel-hypothesis", "builder")
    assert "checkout" in diagnosis.next_observation
    assert diagnosis.next_observation != diagnose_retry(replace(METADATA, attempt=2), [METADATA]).next_observation
    third = replace(METADATA, attempt=3)
    assert diagnose_retry(third, [second, METADATA]).kind == "identical-failure"


def test_new_concrete_cause_changes_the_observation():
    changed = replace(METADATA, attempt=2, cause="round-mismatch", hypothesis=None)
    diagnosis = diagnose_retry(changed, [METADATA])
    assert diagnosis.kind == "novel-hypothesis"
    assert "round" in diagnosis.next_observation


def test_assertion_repeat_ignores_attempts_on_other_heads_and_checks():
    first = Attempt(HEAD, "test_save", 1, "assertion-failed")
    history = [replace(first, head="b" * 40, cause="runner-lost"), METADATA, first]
    result = diagnose_retry(replace(first, attempt=2), history)
    assert result.kind == "identical-failure"
    assert "actual and expected" in result.next_observation


@pytest.mark.parametrize(("cause", "kind", "owner", "observation"), [
    ("runner-lost", "infrastructure-interruption", "infrastructure", "runner"),
    ("qa-env-failed", "infrastructure-interruption", "infrastructure", "setup"),
    ("missing-proof", "missing-proof", "builder", "criterion"),
    ("conflicting-requirements", "product-ambiguity", "product", "expected behavior"),
])
def test_direct_evidence_identifies_the_next_observation(cause, kind, owner, observation):
    current = Attempt(HEAD, "build", 2, cause)
    result = diagnose_retry(current, [replace(current, attempt=1)])
    assert (result.kind, result.owner) == (kind, owner)
    assert observation in result.next_observation


def test_3695_resumed_evidence_approval_stranded_in_review():
    revise = Attempt(HEAD, "qa-evidence", 1, "waiting-max-unsat")
    approved = replace(revise, attempt=2, cause="evidence-check-approved")
    stranded = ReviewState(head=HEAD, workflow_state="review", approved_head=None, open_jobs=0)

    diagnosis = diagnose_retry(approved, [revise], review=stranded)
    assert (diagnosis.kind, diagnosis.owner) == ("stranded-approval", "dispatcher")
    assert "approved_head" in diagnosis.next_observation
    assert "wake" in diagnosis.next_observation

    for state in (
        None,
        replace(stranded, head="b" * 40),
        replace(stranded, approved_head=HEAD),
        replace(stranded, open_jobs=1),
        replace(stranded, workflow_state="merge-queue"),
    ):
        assert diagnose_retry(approved, [revise], review=state).kind == "unknown"
    moved = replace(approved, head="b" * 40)
    assert diagnose_retry(moved, [revise], review=stranded).kind == "unknown"
    other = replace(approved, check="build")
    assert diagnose_retry(other, [replace(revise, check="build")], review=stranded).kind == "unknown"


def test_formatting_and_replayed_reports_do_not_create_evidence():
    formatted = replace(METADATA, attempt=2, cause=" **HEAD**  Mismatch. ", hypothesis="`Stale`:\n BRIEF")
    history = [METADATA, replace(METADATA, cause="head_mismatch"), formatted]
    assert diagnose_retry(formatted, history).kind == "identical-failure"


@pytest.mark.parametrize("previous", [
    replace(METADATA, head="b" * 40),
    replace(METADATA, check="other-check"),
    replace(METADATA, attempt=2),
    replace(METADATA, attempt=3),
    replace(METADATA, cause="unknown"),
])
def test_no_comparable_earlier_attempt_is_unknown(previous):
    result = diagnose_retry(replace(METADATA, attempt=2), [previous])
    assert result.kind == "unknown" and result.owner is None
    assert result.next_observation


@pytest.mark.parametrize("change", [
    {"cause": ""}, {"cause": None}, {"cause": "failure"}, {"cause": "missing proof or fixture unavailable"},
    {"attempt": 0}, {"attempt": True}, {"head": None}, {"check": ""}, {"check": None},
    {"hypothesis": "unknown"}, {"hypothesis": None}, {"hypothesis": "???"},
])
def test_ambiguous_evidence_stays_unknown(change):
    second = replace(METADATA, attempt=2)
    assert diagnose_retry(replace(second, **change), [METADATA]).kind == "unknown"


def test_unclear_intervening_cause_cannot_establish_novelty():
    unclear = replace(METADATA, attempt=2, cause="unknown")
    changed = replace(METADATA, attempt=3, hypothesis="wrong checkout")
    assert diagnose_retry(changed, [METADATA, unclear]).kind == "unknown"


def test_conflicting_reports_for_one_attempt_are_not_a_retry():
    current = replace(METADATA, attempt=2)
    outage = replace(current, cause="fixture-unavailable", hypothesis=None)
    assert diagnose_retry(current, [METADATA, outage]).kind == "unknown"


def test_analysis_leaves_history_and_dispatch_storage_untouched(tmp_path, monkeypatch):
    database = tmp_path / "orch.db"
    monkeypatch.setenv("ORCH_DB", str(database))
    history = [METADATA]
    current = replace(METADATA, attempt=2)
    assert diagnose_retry(current, history) == diagnose_retry(current, history)
    assert history == [METADATA]
    assert not database.exists()
