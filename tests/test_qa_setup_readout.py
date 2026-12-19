import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib.dispatch.schema import StateSchema
from lib.qa_cloud import BACKOFF_SECONDS, CIRCUIT_BACKOFF_SECONDS, CIRCUIT_THRESHOLD, _runner_failed
from lib.qa_lane_progress import LaunchFailureClass, Milestone
from lib.qa_runners.claude_cloud import ProjectSetupFailure
from lib.qa_setup_readout import (
    Evidence, Launch, LimitRefusal, PersistedPause, Report, RunEnd, limit_readout, load_evidence, pause_scope,
    readout, service_readout,
)
from lib.queue import SQLiteJobQueue

REPO = "acme/app"
OTHER = "acme/other"
CLAUDE = "claude-cloud"
CURSOR = "cursor-cloud"
T0 = 1_000_000.0
REFUSED = ProjectSetupFailure.WORKSPACE_REFUSED
WEEK = 7 * 86400


def _streak(tags, *, repo=REPO, start=T0):
    return [RunEnd(start + n * 60, repo, CLAUDE, blocked=True, setup_failure=tag) for n, tag in enumerate(tags)]


def _replay(runs, cutoff):
    return pause_scope(Evidence(runs=tuple(runs), complete_from=T0 - 1), REPO, CLAUDE, cutoff)


def _worker_rows(tmp_path: Path, runs) -> tuple[tuple, tuple]:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: T0)

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(db)
        connection.row_factory = sqlite3.Row
        return connection

    StateSchema(state_path=db, connect=connect).initialize()
    with closing(connect()) as connection:
        for run in runs:
            _runner_failed(connection, run.repo, CLAUDE, "LaunchFailed", run.at, setup_failure=run.setup_failure)
        failures = connection.execute(
            "SELECT failures, setup_failure, paused_until FROM qa_runner_failures WHERE repo = ?", (REPO,)
        ).fetchone()
        backoff = connection.execute("SELECT until FROM qa_runner_backoff WHERE runner = ?", (CLAUDE,)).fetchone()
    return tuple(failures), (backoff[0] if backoff else None,)


@pytest.mark.parametrize(
    ("tags", "scope", "cause"),
    [
        ([REFUSED] * 10, "project", "workspace-refused"),
        ([None] + [REFUSED] * 9, "shared", "untagged-failure"),
        ([REFUSED] * 9 + [None], "shared", "untagged-failure"),
    ],
    ids=["nine-tagged-plus-one", "older-untagged", "newest-untagged"],
)
def test_replay_matches_the_worker_circuit(tmp_path: Path, tags, scope, cause) -> None:
    runs = _streak(tags)
    cutoff = runs[-1].at + 1
    read = _replay(runs, cutoff)
    (failures, tag, paused_until), (backoff_until,) = _worker_rows(tmp_path, runs)

    assert (read.scope, read.cause, read.source) == (scope, cause, "replay")
    assert failures == len(tags) > CIRCUIT_THRESHOLD
    assert read.project_until == paused_until
    assert read.shared_until == backoff_until
    assert (tag is None) == (scope == "shared")


def test_tagged_pause_holds_one_project_and_shared_pause_holds_every_project() -> None:
    runs = _streak([REFUSED] * 5) + _streak([None] * 5, repo=OTHER, start=T0 + 1000)
    cutoff = T0 + 2000
    evidence = Evidence(runs=tuple(runs), complete_from=T0 - 1)

    mine = pause_scope(evidence, REPO, CLAUDE, cutoff)
    theirs = pause_scope(evidence, OTHER, CLAUDE, cutoff)

    assert (mine.scope, mine.cause) == ("both", "workspace-refused")
    assert (theirs.scope, theirs.cause) == ("shared", "untagged-failure")
    assert mine.project_until == runs[4].at + CIRCUIT_BACKOFF_SECONDS


def test_persisted_scope_wins_over_replay_at_the_cutoff() -> None:
    cutoff = T0 + 100
    row = PersistedPause(cutoff, REPO, CLAUDE, 6, None, None, cutoff + 900)
    evidence = Evidence(runs=tuple(_streak([REFUSED] * 6)), persisted=(row,), complete_from=T0 - 1)

    read = pause_scope(evidence, REPO, CLAUDE, cutoff)

    assert (read.scope, read.cause, read.source) == ("shared", "untagged-failure", "persisted")


def test_overwritten_past_window_is_unknown() -> None:
    later = T0 + 5000
    rewritten = PersistedPause(later, REPO, CLAUDE, 7, REFUSED.value, later - 10 + CIRCUIT_BACKOFF_SECONDS, None)
    deleted = PersistedPause(later, REPO, CLAUDE, None, None, None, None)

    for row in (rewritten, deleted):
        read = pause_scope(Evidence(persisted=(row,)), REPO, CLAUDE, T0)
        assert (read.scope, read.unknown) == ("unknown", "window-overwritten")


def test_past_window_kept_when_the_persisted_pause_was_written_by_then() -> None:
    written = T0 - 60
    row = PersistedPause(T0 + 600, REPO, CLAUDE, 5, REFUSED.value, written + CIRCUIT_BACKOFF_SECONDS, None)

    assert pause_scope(Evidence(persisted=(row,)), REPO, CLAUDE, T0).scope == "project"
    rewrite = RunEnd(T0 + 300, OTHER, CLAUDE, blocked=True)
    assert pause_scope(Evidence(persisted=(row,), runs=(rewrite,)), REPO, CLAUDE, T0).unknown == "window-overwritten"


def test_matching_eligibility_times_do_not_establish_scope() -> None:
    until = T0 + CIRCUIT_BACKOFF_SECONDS
    tagged = PersistedPause(T0, REPO, CLAUDE, 5, REFUSED.value, until, until)
    no_circuit = PersistedPause(T0, OTHER, CLAUDE, None, None, None, until)

    assert pause_scope(Evidence(persisted=(tagged,)), REPO, CLAUDE, T0).scope == "both"
    other = pause_scope(Evidence(persisted=(no_circuit,)), OTHER, CLAUDE, T0)
    assert (other.scope, other.cause) == ("shared", "unknown")
    assert pause_scope(Evidence(), REPO, CLAUDE, T0).unknown == "no-history"


def test_monthly_refusal_rate_limit_retry_and_weekly_reset_are_distinct() -> None:
    monthly = LimitRefusal(T0, CLAUDE, "monthly-usage", reset_at=T0 + 300, reset_window="monthly", account="runner")
    rate = LimitRefusal(T0, CURSOR, "rate-limit")
    weekly = LimitRefusal(
        T0, CLAUDE, "rate-limit", source="provider-usage", reset_at=T0 + WEEK, reset_window="weekly", account="shared",
    )

    untrusted = limit_readout(Evidence(limits=(monthly, rate)), CLAUDE, T0 + 1)
    transient = limit_readout(Evidence(limits=(monthly, rate)), CURSOR, T0 + 1)
    trusted = limit_readout(Evidence(limits=(weekly,)), CLAUDE, T0 + 1)

    assert untrusted.kind == "monthly-usage" and transient.kind == "rate-limit"
    assert untrusted.retry_at == T0 + BACKOFF_SECONDS
    assert (untrusted.reset_at, untrusted.reset_window, untrusted.account, untrusted.capped) == ("unknown",) * 4
    assert (trusted.retry_at, trusted.reset_at) == (T0 + BACKOFF_SECONDS, T0 + WEEK)
    assert (trusted.reset_window, trusted.account, trusted.capped) == ("weekly", "shared", "yes")


def test_expired_retry_is_eligible_but_proves_no_balance_or_service() -> None:
    evidence = Evidence(
        configured={REPO: (CLAUDE,)}, persisted=(PersistedPause(T0 + 400, REPO, CLAUDE, None, None, None, None),),
        limits=(LimitRefusal(T0, CLAUDE, "monthly-usage"),),
    )

    limit = limit_readout(evidence, CLAUDE, T0 + 400)
    service = service_readout(evidence, REPO, CLAUDE, T0 + 400)

    assert limit.capped == "unknown"
    assert (service.eligible, service.accepted, service.proved) == ("yes", False, "no")


def test_refused_workspace_is_not_an_accepted_lane_without_boot() -> None:
    refused = Launch(T0, REPO, CLAUDE, "b1", failure=LaunchFailureClass.WORKSPACE_REFUSED, setup_failure=REFUSED)
    accepted = Launch(T0, OTHER, CLAUDE, "b2", reached=Milestone.CHECKOUT_DONE)
    evidence = Evidence(configured={REPO: (CLAUDE,), OTHER: (CLAUDE,)}, launches=(refused, accepted))

    mine = service_readout(evidence, REPO, CLAUDE, T0 + 1)
    theirs = service_readout(evidence, OTHER, CLAUDE, T0 + 1)

    assert (mine.refused_before_submission, mine.accepted, mine.accepted_without_boot) == (
        "workspace-refused", False, False,
    )
    assert (theirs.refused_before_submission, theirs.accepted, theirs.accepted_without_boot) == (None, True, True)
    assert (mine.proved, theirs.proved) == ("no", "no")


def test_a_report_is_never_a_provider_run() -> None:
    evidence = Evidence(configured={REPO: (CLAUDE,)}, reports=(Report(T0, REPO, CLAUDE, "pass"),))

    read = service_readout(evidence, REPO, CLAUDE, T0 + 1)

    assert (read.accepted, read.proved, read.reports_without_receipt) == (False, "no", 1)


def test_a_different_checkout_cannot_clear_this_projects_refusal() -> None:
    refused = Launch(T0, REPO, CLAUDE, "b1", failure=LaunchFailureClass.WORKSPACE_REFUSED, setup_failure=REFUSED)
    elsewhere = Launch(T0 + 10, OTHER, CLAUDE, "b9", reached=Milestone.BUNDLE, outcome="pass")
    other_binding = Launch(T0 + 20, REPO, CLAUDE, "b2", reached=Milestone.BUNDLE, outcome="pass")
    same = Launch(T0 + 30, REPO, CLAUDE, "b1", reached=Milestone.BUNDLE, outcome="fail")
    base = Evidence(configured={REPO: (CLAUDE,)}, bindings={(REPO, CLAUDE): "b1"})

    def read(*launches):
        return service_readout(Evidence(**{**vars(base), "launches": launches}), REPO, CLAUDE, T0 + 100)

    assert (read(refused, elsewhere).refusal_open, read(refused, elsewhere).proved) == (True, "no")
    assert (read(refused, other_binding).refusal_open, read(refused, other_binding).proved) == (True, "recorded-only")
    assert (read(refused, same).refusal_open, read(refused, same).proved) == (False, "current")
    assert read(refused, same).accepted_without_boot is False


def test_changed_or_unknown_binding_limits_the_claim_to_its_observation() -> None:
    proof = Launch(T0, REPO, CURSOR, "old", reached=Milestone.BUNDLE, outcome="pass")
    changed = Evidence(configured={REPO: (CURSOR,)}, bindings={(REPO, CURSOR): "new"}, launches=(proof,))
    unknown = Evidence(configured={REPO: (CURSOR,)}, launches=(proof,))

    for evidence, binding in ((changed, "changed"), (unknown, "unknown")):
        read = service_readout(evidence, REPO, CURSOR, T0 + 1)
        assert (read.proved, read.proved_at, read.binding) == ("recorded-only", T0, binding)


def test_ladder_separates_configured_eligible_refused_accepted_and_proved_per_runner() -> None:
    payload = {
        "configured": {REPO: [CLAUDE, CURSOR]},
        "bindings": [{"repo": REPO, "runner": CURSOR, "binding": "/home/alice/private/checkout"}],
        "complete_from": T0 - 1,
        "runs": [{"at": T0 + n, "repo": REPO, "runner": CLAUDE, "blocked": True, "setup_failure": "workspace-refused"}
                 for n in range(CIRCUIT_THRESHOLD)],
        "launches": [
            {"at": T0, "repo": REPO, "runner": CLAUDE, "binding": "/home/alice/private/checkout",
             "failure": "workspace-refused", "setup_failure": "workspace-refused"},
            {"at": T0 + 5, "repo": REPO, "runner": CURSOR, "binding": "/home/alice/private/checkout",
             "reached": "BUNDLE", "outcome": "pass"},
        ],
        "limits": [{"at": T0, "runner": CURSOR, "kind": "rate-limit"}],
    }

    result = readout(load_evidence(payload), REPO, T0 + BACKOFF_SECONDS + 10)
    claude, cursor = result["runners"][CLAUDE], result["runners"][CURSOR]

    assert claude["pause"]["scope"] == "project"
    assert (claude["service"]["configured"], claude["service"]["eligible"], claude["service"]["proved"]) == (
        True, "no", "no",
    )
    assert claude["service"]["refusal_open"] is True
    assert (cursor["service"]["eligible"], cursor["service"]["proved"], cursor["service"]["accepted"]) == (
        "yes", "current", True,
    )
    text = json.dumps(result)
    assert "alice" not in text and "/home" not in text and "acme" not in text


@pytest.mark.parametrize(
    "bad",
    [
        {"launches": [{"at": T0, "repo": REPO, "runner": CLAUDE, "binding": "b", "message": "raw provider text"}]},
        {"launches": [{"at": T0, "repo": REPO, "runner": CLAUDE, "binding": "b", "failure": "trust prompt said no"}]},
        {"limits": [{"at": T0, "runner": CLAUDE, "kind": "monthly-usage", "account": "alice@example.com"}]},
        {"runs": [{"at": T0, "repo": REPO, "runner": CLAUDE, "blocked": "yes"}]},
        {"persisted": [{"observed_at": float("nan"), "repo": REPO, "runner": CLAUDE, "failures": 1,
                        "setup_failure": None, "paused_until": None, "backoff_until": None}]},
    ],
    ids=["raw-message", "free-text-reason", "identity", "non-flag", "non-finite-time"],
)
def test_unbounded_input_is_refused(bad) -> None:
    with pytest.raises(ValueError) as error:
        load_evidence(bad)
    assert "alice" not in str(error.value) and "raw provider" not in str(error.value)


def test_replay_seeds_the_streak_from_a_persisted_snapshot() -> None:
    snapshot = PersistedPause(T0, REPO, CLAUDE, CIRCUIT_THRESHOLD - 1, None, None, None)
    fifth = RunEnd(T0 + 1, REPO, CLAUDE, blocked=True, setup_failure=REFUSED)
    evidence = Evidence(persisted=(snapshot,), runs=(fifth,), complete_from=T0)

    read = pause_scope(evidence, REPO, CLAUDE, T0 + 2)

    assert (read.scope, read.cause, read.shared_until) == ("shared", "untagged-failure", T0 + 1 + CIRCUIT_BACKOFF_SECONDS)
    assert pause_scope(evidence, REPO, CLAUDE, T0 + 0.5).scope == "none"


def test_shared_backoff_holds_every_project_on_the_runner() -> None:
    row = PersistedPause(T0, REPO, CLAUDE, CIRCUIT_THRESHOLD, None, None, T0 + CIRCUIT_BACKOFF_SECONDS)
    evidence = Evidence(configured={OTHER: (CLAUDE,)}, persisted=(row,), complete_from=T0)

    read = pause_scope(evidence, OTHER, CLAUDE, T0)
    unknown = pause_scope(Evidence(configured={OTHER: (CLAUDE,)}, persisted=(row,)), OTHER, CLAUDE, T0)

    assert (read.scope, read.cause, read.shared_until) == ("shared", "unknown", T0 + CIRCUIT_BACKOFF_SECONDS)
    assert service_readout(evidence, OTHER, CLAUDE, T0).eligible == "no"
    assert (unknown.scope, unknown.shared_until) == ("unknown", T0 + CIRCUIT_BACKOFF_SECONDS)
    assert service_readout(Evidence(configured={OTHER: (CLAUDE,)}, persisted=(row,)), OTHER, CLAUDE, T0).eligible == "no"
    assert pause_scope(evidence, OTHER, CLAUDE, T0 + CIRCUIT_BACKOFF_SECONDS).scope == "none"


def test_a_later_error_does_not_end_an_active_trusted_cap() -> None:
    weekly = LimitRefusal(10, CLAUDE, "rate-limit", "provider-usage", 604810, "weekly", "runner")
    later = LimitRefusal(400, CLAUDE, "rate-limit")
    evidence = Evidence(configured={REPO: (CLAUDE,)}, complete_from=0, limits=(weekly, later))

    read = limit_readout(evidence, CLAUDE, 1000)

    assert (read.retry_at, read.reset_at, read.reset_window, read.account, read.capped) == (
        400 + BACKOFF_SECONDS, 604810, "weekly", "runner", "yes",
    )
    assert service_readout(evidence, REPO, CLAUDE, 1000).eligible == "no"
    assert limit_readout(evidence, CLAUDE, 604810).capped == "unknown"


def test_a_receipt_is_matched_to_its_own_run() -> None:
    accepted = Launch(1, REPO, CLAUDE, "b1", reached=Milestone.RUNNER_ACCEPTED, run="r1")
    refused = Launch(3, REPO, CLAUDE, "b1", failure=LaunchFailureClass.WORKSPACE_REFUSED, run="r2")
    reports = (Report(2, REPO, CLAUDE, "blocked", run="r1"), Report(4, REPO, CLAUDE, "blocked", run="r2"))
    unreferenced = (Report(2, REPO, CLAUDE, "blocked"), Report(4, REPO, CLAUDE, "blocked"))

    def read(*items):
        return service_readout(
            Evidence(configured={REPO: (CLAUDE,)}, launches=(accepted, refused), reports=items), REPO, CLAUDE, 5,
        ).reports_without_receipt

    assert read(*reports) == 1
    assert read(*unreferenced) == "unknown"
    assert read(reports[0]) == 0


def test_resolving_another_checkout_leaves_this_refusal_open() -> None:
    refused_a = Launch(1, REPO, CLAUDE, "A", failure=LaunchFailureClass.WORKSPACE_REFUSED)
    refused_b = Launch(2, REPO, CLAUDE, "B", failure=LaunchFailureClass.WORKSPACE_REFUSED)
    pass_b = Launch(3, REPO, CLAUDE, "B", reached=Milestone.BUNDLE, outcome="pass")
    pass_a = Launch(4, REPO, CLAUDE, "A", reached=Milestone.BUNDLE, outcome="pass")

    def read(*launches):
        evidence = Evidence(configured={REPO: (CLAUDE,)}, bindings={(REPO, CLAUDE): "A"}, launches=launches)
        return service_readout(evidence, REPO, CLAUDE, 10).refusal_open

    assert read(refused_a, refused_b, pass_b) is True
    assert read(refused_a, refused_b, pass_b, pass_a) is False


@pytest.mark.parametrize(
    "bad",
    [
        {"configured": {"p": ["/private/synthetic/path", "user@example.test", "raw provider message"]}},
        {"limits": [{"at": T0, "runner": "user@example.test", "kind": "rate-limit"}]},
        {"reports": [{"at": T0, "repo": REPO, "runner": "/private/synthetic/path", "outcome": "pass"}]},
    ],
    ids=["configured", "limit", "report"],
)
def test_unsupported_runner_names_are_refused(bad) -> None:
    with pytest.raises(ValueError) as error:
        load_evidence(bad)
    assert "private" not in str(error.value) and "example" not in str(error.value)


@pytest.mark.parametrize(
    "evidence",
    [
        Evidence(configured={"p": ("/private/synthetic/path", "user@example.test", "raw provider message")}),
        Evidence(configured={"p": (CLAUDE,)}, limits=(LimitRefusal(T0, CLAUDE, "raw provider message"),)),
        Evidence(
            configured={"p": (CLAUDE,)},
            limits=(
                LimitRefusal(T0, CLAUDE, "rate-limit", "provider-usage", T0 + WEEK, "weekly", "user@example.test"),
            ),
        ),
        Evidence(
            configured={"p": (CLAUDE,)},
            launches=(Launch(T0, "p", CLAUDE, "b", LaunchFailureClass.CHECKOUT, "/private/synthetic/path"),),
        ),
    ],
    ids=["runner", "limit-kind", "account", "refusal-reason"],
)
def test_readout_refuses_unbounded_values_built_without_the_loader(evidence) -> None:
    with pytest.raises(ValueError) as error:
        readout(evidence, "p", T0 + 1)
    assert "private" not in str(error.value) and "example" not in str(error.value) and "raw" not in str(error.value)


def test_readout_emits_supported_runners_built_without_the_loader() -> None:
    result = readout(Evidence(configured={"p": (CLAUDE, CURSOR)}), "p", T0)
    assert list(result["runners"]) == [CLAUDE, CURSOR]
