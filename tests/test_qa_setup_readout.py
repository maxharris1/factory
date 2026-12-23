import ast
import json
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest

from lib.dispatch.schema import StateSchema
from lib.qa_cloud import (
    BACKOFF_SECONDS,
    CIRCUIT_BACKOFF_SECONDS,
    CIRCUIT_THRESHOLD,
    UNRESOLVED_LAUNCH_PAUSE,
    _runner_failed,
)
from lib.qa_lane_progress import LaunchFailureClass, Milestone
from lib.qa_runners.claude_cloud import BotSshTarget, ClaudeCloudConfig, ClaudeCloudRunner, ProjectSetupFailure
from lib.qa_setup_readout import (
    Evidence, Launch, LimitRefusal, PersistedPause, Report, RunEnd, limit_readout, load_evidence, pause_scope,
    readout, service_readout,
)
from lib.queue import SQLiteJobQueue
from scripts import qa_setup_readout as cli_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "qa_setup_readout.py"
OPERATIONS_DOC = ROOT / "knowledge-base" / "OPERATIONS.md"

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
        ([REFUSED] * 5 + [ProjectSetupFailure.BASE_MISSING] * 5, "project", "base-missing"),
        ([UNRESOLVED_LAUNCH_PAUSE] * 10, "project", "launch-unresolved"),
        ([UNRESOLVED_LAUNCH_PAUSE] * 9 + [REFUSED], "shared", "untagged-failure"),
        ([REFUSED] * 9 + [UNRESOLVED_LAUNCH_PAUSE], "shared", "untagged-failure"),
        ([None] + [REFUSED] * 9, "shared", "untagged-failure"),
        ([REFUSED] * 9 + [None], "shared", "untagged-failure"),
        ([None] + [UNRESOLVED_LAUNCH_PAUSE] * 9, "shared", "untagged-failure"),
        ([UNRESOLVED_LAUNCH_PAUSE] * 9 + [None], "shared", "untagged-failure"),
    ],
    ids=[
        "nine-tagged-plus-one",
        "mixed-setup-tags-same-family",
        "ten-unresolved",
        "unresolved-then-setup",
        "setup-then-unresolved",
        "older-untagged",
        "newest-untagged",
        "older-untagged-before-unresolved",
        "unresolved-then-untagged",
    ],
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


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _write_fixture(tmp_path: Path, name: str, payload: dict) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _run_cli(
    evidence: Path, *args: str, project: str = REPO, as_of: float = T0 + 100, subprocess_exec: bool = False,
) -> subprocess.CompletedProcess[str]:
    argv = [
        "--evidence", str(evidence),
        "--project", project,
        "--as-of", _utc(as_of),
        *args,
    ]
    if subprocess_exec:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *argv],
            text=True,
            capture_output=True,
            cwd=evidence.parent,
        )
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = cli_script.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())


def _dual_runner_before_payload() -> dict:
    return {
        "configured": {REPO: [CLAUDE, CURSOR]},
        "bindings": [
            {"repo": REPO, "runner": CLAUDE, "binding": "/private/host/claude-bot/checkout-a"},
            {"repo": REPO, "runner": CURSOR, "binding": "/private/host/cursor-bot/checkout-b"},
        ],
        "complete_from": T0 - 60,
        "runs": [
            {"at": T0 + n * 10, "repo": REPO, "runner": CLAUDE, "blocked": True, "setup_failure": "workspace-refused"}
            for n in range(CIRCUIT_THRESHOLD)
        ],
        "launches": [
            {
                "at": T0,
                "repo": REPO,
                "runner": CLAUDE,
                "binding": "/private/host/claude-bot/checkout-a",
                "failure": "workspace-refused",
                "setup_failure": "workspace-refused",
                "run": "run-secret-claude-1",
            },
        ],
        "limits": [
            {
                "at": T0 + 20,
                "runner": CURSOR,
                "kind": "monthly-usage",
                "source": "provider-usage",
                "reset_at": T0 + WEEK,
                "reset_window": "monthly",
                "account": "shared",
            },
        ],
        "readers": [
            {"at": T0 + 50, "runner": CLAUDE, "reader": "pause", "status": "available"},
            {"at": T0 + 50, "runner": CLAUDE, "reader": "usage", "status": "available"},
            {"at": T0 + 50, "runner": CLAUDE, "reader": "progress", "status": "available"},
            {"at": T0 + 50, "runner": CURSOR, "reader": "pause", "status": "available"},
            {"at": T0 + 50, "runner": CURSOR, "reader": "usage", "status": "available"},
            {"at": T0 + 50, "runner": CURSOR, "reader": "progress", "status": "available"},
        ],
    }


def test_cli_redacted_fixture_shows_route_refusals_quality_scope_retry_and_recovery(tmp_path: Path) -> None:
    fixture = _write_fixture(tmp_path, "before.json", _dual_runner_before_payload())
    original = fixture.read_bytes()
    cutoff = T0 + 100

    json_res = _run_cli(fixture, "--format", "json", as_of=cutoff, subprocess_exec=True)
    assert json_res.returncode == 0, json_res.stderr
    report = json.loads(json_res.stdout)

    assert report["as_of"] == _utc(cutoff)
    assert report["route"] == [CLAUDE, CURSOR]
    claude, cursor = report["runners"][CLAUDE], report["runners"][CURSOR]

    assert (claude["position"], claude["role"]) == (1, "primary")
    assert claude["refusal"]["category"] == "workspace-refused"
    assert claude["evidence_quality"]["status"] == "complete"
    assert claude["scope"]["pause"] == "project"
    assert claude["next_retry"]["project_pause_until"] == _utc(T0 + (CIRCUIT_THRESHOLD - 1) * 10 + CIRCUIT_BACKOFF_SECONDS)
    assert claude["recovery"]["status"] == "unrecovered"
    assert claude["recovery"]["proved"] == "no"
    assert claude["next_action"]["code"] == "attended-workspace-trust"
    assert claude["next_action"]["owner"] == "host-operator"

    assert (cursor["position"], cursor["role"]) == (2, "fallback")
    assert cursor["refusal"]["category"] == "monthly-usage"
    assert cursor["evidence_quality"]["status"] == "complete"
    assert cursor["scope"]["pause"] == "none"
    assert cursor["scope"]["account"] == "shared"
    assert cursor["next_retry"]["worker_retry_at"] == _utc(T0 + 20 + BACKOFF_SECONDS)
    assert cursor["next_retry"]["provider_reset_at"] == _utc(T0 + WEEK)
    assert cursor["next_retry"]["provider_reset_window"] == "monthly"
    assert cursor["recovery"]["status"] == "unrecovered"
    assert cursor["next_action"]["code"] == "wait-reset-or-owner-spending"
    assert cursor["next_action"]["owner"] == "product-owner"

    text_res = _run_cli(fixture, "--format", "text", as_of=cutoff, subprocess_exec=True)
    assert text_res.returncode == 0, text_res.stderr
    assert "1. claude-cloud (primary)" in text_res.stdout
    assert "2. cursor-cloud (fallback)" in text_res.stdout
    assert "workspace-refused" in text_res.stdout
    assert "monthly-usage" in text_res.stdout
    assert "attended-workspace-trust" in text_res.stdout
    assert "wait-reset-or-owner-spending" in text_res.stdout

    for output in (json_res.stdout, text_res.stdout):
        for secret in ("acme", "/private", "claude-bot", "cursor-bot", "checkout-a", "run-secret"):
            assert secret not in output
    assert fixture.read_bytes() == original


def test_cli_missing_and_later_only_records_stay_unknown(tmp_path: Path) -> None:
    cutoff = T0 + 100
    later_only = {
        "configured": {REPO: [CLAUDE, CURSOR]},
        "complete_from": cutoff + 10,
        "persisted": [
            {
                "observed_at": cutoff + 60,
                "repo": REPO,
                "runner": CLAUDE,
                "failures": None,
                "setup_failure": None,
                "paused_until": None,
                "backoff_until": None,
            },
        ],
        "limits": [
            {"at": cutoff + 30, "runner": CURSOR, "kind": "rate-limit"},
        ],
        "launches": [
            {
                "at": cutoff + 20,
                "repo": REPO,
                "runner": CLAUDE,
                "binding": "b1",
                "reached": "BUNDLE",
                "outcome": "pass",
            },
        ],
        "readers": [
            {"at": cutoff + 1, "runner": CLAUDE, "reader": "pause", "status": "available"},
            {"at": cutoff + 1, "runner": CLAUDE, "reader": "usage", "status": "available"},
            {"at": cutoff + 1, "runner": CLAUDE, "reader": "progress", "status": "available"},
        ],
    }
    fixture = _write_fixture(tmp_path, "later.json", later_only)
    res = _run_cli(fixture, "--format", "json", as_of=cutoff)
    assert res.returncode == 0, res.stderr
    report = json.loads(res.stdout)

    for runner in (CLAUDE, CURSOR):
        item = report["runners"][runner]
        assert item["refusal"]["category"] == "unknown"
        assert item["scope"]["pause"] == "unknown"
        assert item["service"]["eligible"] == "unknown"
        assert item["evidence_quality"]["status"] == "unknown"
        assert item["evidence_quality"]["history"] == "missing-or-later-only"
        assert item["evidence_quality"]["readers"] == {
            "pause": "unknown", "usage": "unknown", "progress": "unknown",
        }
        assert item["recovery"]["status"] == "unknown"
        assert item["recovery"]["proved"] == "no"

    missing = _write_fixture(tmp_path, "empty.json", {"configured": {}})
    empty_res = _run_cli(missing, "--format", "json", as_of=cutoff)
    assert empty_res.returncode == 0, empty_res.stderr
    empty_report = json.loads(empty_res.stdout)
    assert empty_report["route"] == []
    assert empty_report["route_status"] == "unknown"


@pytest.mark.parametrize("reader_kind", ["pause", "usage", "progress"])
def test_cli_unavailable_reader_cannot_be_interpreted_as_healthy(tmp_path: Path, reader_kind: str) -> None:
    cutoff = T0 + 100
    payload = {
        "configured": {REPO: [CLAUDE]},
        "bindings": [{"repo": REPO, "runner": CLAUDE, "binding": "b1"}],
        "complete_from": T0 - 10,
        "persisted": [
            {
                "observed_at": cutoff,
                "repo": REPO,
                "runner": CLAUDE,
                "failures": None,
                "setup_failure": None,
                "paused_until": None,
                "backoff_until": None,
            },
        ],
        "launches": [
            {"at": T0 + 10, "repo": REPO, "runner": CLAUDE, "binding": "b1", "reached": "BUNDLE", "outcome": "pass"},
        ],
        "readers": [
            {"at": T0 + 50, "runner": CLAUDE, "reader": "pause", "status": "available"},
            {"at": T0 + 50, "runner": CLAUDE, "reader": "usage", "status": "available"},
            {"at": T0 + 50, "runner": CLAUDE, "reader": "progress", "status": "available"},
            {"at": T0 + 50, "runner": CLAUDE, "reader": reader_kind, "status": "unavailable"},
        ],
    }
    fixture = _write_fixture(tmp_path, f"unavail-{reader_kind}.json", payload)
    res = _run_cli(fixture, "--format", "json", as_of=cutoff)
    assert res.returncode == 0, res.stderr
    item = json.loads(res.stdout)["runners"][CLAUDE]

    assert item["evidence_quality"]["status"] == "unavailable"
    assert item["evidence_quality"]["unavailable_readers"] == [reader_kind]
    assert item["service"]["eligible"] == "unknown"
    assert item["recovery"]["status"] == "unavailable"
    assert item["next_action"]["code"] == "restore-unavailable-reader"
    if reader_kind == "pause":
        assert item["scope"]["pause"] == "unknown"
    if reader_kind == "usage":
        assert item["limit"]["capped"] == "unknown"


@pytest.mark.parametrize(
    ("raw", "extra_args"),
    [
        ('{"configured": {"acme/app": ["claude-cloud"]}, "configured": {}}', ()),
        ('{"configured": {"acme/app": ["claude-cloud"]}, "secret_note": "alice@example.com"}', ()),
        ('{"configured": {"acme/app": ["claude-cloud"]}, "readers": [{"at": 1, "runner": "claude-cloud", "reader": "usage", "status": "bogus"}]}', ()),
        ('{"configured": {"acme/app": ["claude-cloud"]}}', ("--as-of", "2026-12-19T12:00:00-05:00")),
    ],
    ids=["duplicate-key", "unknown-field", "bad-reader-status", "non-utc-cutoff"],
)
def test_cli_refuses_malformed_or_unbounded_fixture_without_leaking(
    tmp_path: Path, raw: str, extra_args: tuple[str, ...],
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(raw, encoding="utf-8")
    argv = ["--evidence", str(path), "--project", REPO]
    if "--as-of" not in extra_args:
        argv.extend(["--as-of", _utc(T0)])
    argv.extend(extra_args)
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = cli_script.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    assert code == 2
    assert stdout.getvalue() == ""
    err = stderr.getvalue()
    assert "cannot read" in err or "UTC" in err
    assert "alice" not in err and "bogus" not in err


def _after_payload(
    *,
    binding: str = "/private/host/claude-bot/checkout-a",
    launches: list[dict] | None = None,
    reports: list[dict] | None = None,
    readers: list[dict] | None = None,
    persisted: list[dict] | None = None,
) -> dict:
    base = _dual_runner_before_payload()
    base["bindings"] = [
        {"repo": REPO, "runner": CLAUDE, "binding": binding},
        {"repo": REPO, "runner": CURSOR, "binding": "/private/host/cursor-bot/checkout-b"},
    ]
    if launches is not None:
        base["launches"] = base["launches"] + launches
    if reports is not None:
        base["reports"] = reports
    if readers is not None:
        base["readers"] = readers
    if persisted is not None:
        base["persisted"] = persisted
    return base


def test_checklist_before_and_after_requires_right_binding_boot_evidence_and_settlement(tmp_path: Path) -> None:
    before_cutoff = T0 + 100
    after_cutoff = T0 + 5000
    before = _write_fixture(tmp_path, "before.json", _dual_runner_before_payload())

    def check(name: str, payload: dict) -> dict:
        after = _write_fixture(tmp_path, f"{name}.json", payload)
        res = _run_cli(
            before,
            "--after-evidence", str(after),
            "--after-as-of", _utc(after_cutoff),
            "--format", "json",
            as_of=before_cutoff,
        )
        assert res.returncode == 0, res.stderr
        for secret in ("acme", "/private", "claude-bot", "checkout-a", "run-secret"):
            assert secret not in res.stdout
        return json.loads(res.stdout)["checklist"][CLAUDE]

    clear_persisted = [
        {
            "observed_at": after_cutoff,
            "repo": REPO,
            "runner": CLAUDE,
            "failures": None,
            "setup_failure": None,
            "paused_until": None,
            "backoff_until": None,
        },
    ]

    expired_only = check("expired", _after_payload(persisted=clear_persisted))
    assert (expired_only["status"], expired_only["declared_recovered"]) == ("still-refused", False)
    assert expired_only["checks"]["accepted_on_right_binding"] is False

    wrong_binding = check(
        "wrong-binding",
        _after_payload(
            persisted=clear_persisted,
            launches=[
                {
                    "at": before_cutoff + 200,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/other-checkout",
                    "reached": "BUNDLE",
                    "outcome": "pass",
                    "run": "r-wrong",
                },
                {
                    "at": before_cutoff + 250,
                    "repo": OTHER,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/checkout-a",
                    "reached": "BUNDLE",
                    "outcome": "pass",
                    "run": "r-other-repo",
                },
            ],
        ),
    )
    assert wrong_binding["declared_recovered"] is False
    assert wrong_binding["checks"]["accepted_on_right_binding"] is False

    report_only = check(
        "report-only",
        _after_payload(
            persisted=clear_persisted,
            reports=[{"at": before_cutoff + 300, "repo": REPO, "runner": CLAUDE, "outcome": "pass", "run": "r-ghost"}],
        ),
    )
    assert report_only["declared_recovered"] is False
    assert report_only["checks"]["accepted_on_right_binding"] is False

    no_boot = check(
        "no-boot",
        _after_payload(
            persisted=clear_persisted,
            launches=[
                {
                    "at": before_cutoff + 300,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/checkout-a",
                    "reached": "CHECKOUT_DONE",
                    "run": "r-stall-1",
                },
            ],
        ),
    )
    assert (no_boot["status"], no_boot["declared_recovered"]) == ("accepted-stall", False)
    assert no_boot["escalation"] == "escalate-accepted-stall"
    assert no_boot["checks"] == {
        "accepted_on_right_binding": True,
        "boot": False,
        "scenario_evidence": False,
        "settlement": False,
    }

    no_bundle = check(
        "no-bundle",
        _after_payload(
            persisted=clear_persisted,
            launches=[
                {
                    "at": before_cutoff + 300,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/checkout-a",
                    "reached": "CHECKPOINT",
                    "run": "r-stall-2",
                },
            ],
        ),
    )
    assert (no_bundle["status"], no_bundle["declared_recovered"]) == ("accepted-stall", False)
    assert no_bundle["escalation"] == "escalate-accepted-stall"
    assert no_bundle["checks"] == {
        "accepted_on_right_binding": True,
        "boot": True,
        "scenario_evidence": False,
        "settlement": False,
    }

    unsettled = check(
        "unsettled",
        _after_payload(
            persisted=clear_persisted,
            launches=[
                {
                    "at": before_cutoff + 300,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/checkout-a",
                    "reached": "BUNDLE",
                    "outcome": "blocked",
                    "run": "r-stall-3",
                },
            ],
        ),
    )
    assert (unsettled["status"], unsettled["declared_recovered"]) == ("accepted-stall", False)
    assert unsettled["checks"]["scenario_evidence"] is True
    assert unsettled["checks"]["settlement"] is False

    blind_after = check(
        "blind-after",
        _after_payload(
            persisted=clear_persisted,
            launches=[
                {
                    "at": before_cutoff + 300,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/checkout-a",
                    "reached": "BUNDLE",
                    "outcome": "pass",
                    "run": "r-ok-blind",
                },
            ],
            readers=[
                {"at": after_cutoff - 10, "runner": CLAUDE, "reader": "pause", "status": "available"},
                {"at": after_cutoff - 10, "runner": CLAUDE, "reader": "usage", "status": "unavailable"},
                {"at": after_cutoff - 10, "runner": CLAUDE, "reader": "progress", "status": "available"},
            ],
        ),
    )
    assert (blind_after["status"], blind_after["declared_recovered"]) == ("reader-unavailable", False)

    switched_binding = check(
        "switched-binding",
        _after_payload(
            binding="/private/host/claude-bot/checkout-new",
            persisted=clear_persisted,
            launches=[
                {
                    "at": before_cutoff + 300,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "binding": "/private/host/claude-bot/checkout-new",
                    "reached": "BUNDLE",
                    "outcome": "pass",
                    "run": "r-new-binding",
                },
            ],
        ),
    )
    assert (switched_binding["status"], switched_binding["declared_recovered"]) == ("still-refused", False)
    assert switched_binding["escalation"] is None

    recovered_payload = _after_payload(
        persisted=clear_persisted,
        launches=[
            {
                "at": before_cutoff + 300,
                "repo": REPO,
                "runner": CLAUDE,
                "binding": "/private/host/claude-bot/checkout-a",
                "reached": "BUNDLE",
                "outcome": "pass",
                "run": "r-recovered",
            },
        ],
        reports=[{"at": before_cutoff + 320, "repo": REPO, "runner": CLAUDE, "outcome": "pass", "run": "r-recovered"}],
        readers=[
            {"at": after_cutoff - 10, "runner": CLAUDE, "reader": "pause", "status": "available"},
            {"at": after_cutoff - 10, "runner": CLAUDE, "reader": "usage", "status": "available"},
            {"at": after_cutoff - 10, "runner": CLAUDE, "reader": "progress", "status": "available"},
            {"at": after_cutoff - 10, "runner": CURSOR, "reader": "pause", "status": "available"},
            {"at": after_cutoff - 10, "runner": CURSOR, "reader": "usage", "status": "available"},
            {"at": after_cutoff - 10, "runner": CURSOR, "reader": "progress", "status": "available"},
        ],
    )
    recovered = check("recovered", recovered_payload)
    assert (recovered["status"], recovered["declared_recovered"], recovered["escalation"]) == ("recovered", True, None)
    assert recovered["checks"] == {
        "accepted_on_right_binding": True,
        "boot": True,
        "scenario_evidence": True,
        "settlement": True,
    }

    after_stall_path = tmp_path / "no-boot.json"
    text_res = _run_cli(
        before,
        "--after-evidence", str(after_stall_path),
        "--after-as-of", _utc(after_cutoff),
        "--format", "text",
        as_of=before_cutoff,
        subprocess_exec=True,
    )
    assert text_res.returncode == 0, text_res.stderr
    assert "accepted-stall" in text_res.stdout
    assert "escalate-accepted-stall" in text_res.stdout


def test_script_has_no_provider_probe_or_executable_trust_action() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"), filename=str(SCRIPT))
    forbidden_imports = {"subprocess", "socket", "urllib", "http", "requests", "pty", "sqlite3", "shutil"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id == "os":
                assert fn.attr not in {"system", "popen", "execv", "execve", "execvp", "execvpe", "spawnv"}
            elif isinstance(fn, ast.Name):
                assert fn.id not in {"eval", "exec"}
    assert imported.isdisjoint(forbidden_imports), imported & forbidden_imports


def test_operations_guide_documents_attended_recovery_and_claude_cloud_rules(tmp_path: Path) -> None:
    doc = OPERATIONS_DOC.read_text(encoding="utf-8")
    assert "## Diagnose QA setup readiness and recover" in doc
    section = doc.split("## Diagnose QA setup readiness and recover", 1)[1].split("\n## ", 1)[0]

    section_lower = section.lower()
    for required in (
        "scripts/qa_setup_readout.py",
        "--evidence",
        "--project",
        "--as-of",
        "--after-evidence",
        "orch_host",
        "remote_target_from_machines",
        "ORCH_QA_CLAUDE_WORK_ROOT",
        "workdir_root",
        "checkouts/<owner>__<repo>/<branch_slug>",
        "ORCH_QA_CLAUDE_ENVIRONMENTS",
        "ORCH_QA_CLAUDE_CONFIG_DIR",
        "ccpool_",
        "/remote-env",
        "AccountPool",
        "folder-specific",
        "ambiguous",
        "confirmed reset",
        "spending decision",
        "naturally accepted",
        "boot",
        "scenario evidence",
        "settlement",
        "qa_stage_watch.py",
        "unavailable",
    ):
        assert required.lower() in section_lower, f"missing {required!r} in OPERATIONS.md section"

    runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=None, work_root=tmp_path / "qa-root"), home=tmp_path)
    assert runner.checkout_path_for(REPO, "main") == (tmp_path / "qa-root" / "checkouts" / "acme__app" / "main").resolve()
    target = BotSshTarget("box", "box-claude-bot", "claude-bot", "/home/claude-bot/factory-work")
    assert target.work_root == "/home/claude-bot/factory-work/qa-claude"


def _control_before_after() -> tuple[dict, dict]:
    before = {
        "configured": {REPO: [CLAUDE]},
        "bindings": [{"repo": REPO, "runner": CLAUDE, "binding": "A"}],
        "complete_from": 0,
        "launches": [
            {
                "at": 80,
                "repo": REPO,
                "runner": CLAUDE,
                "binding": "A",
                "failure": "workspace-refused",
                "setup_failure": "workspace-refused",
            },
        ],
        "readers": [
            {"at": 90, "runner": CLAUDE, "reader": "pause", "status": "available"},
            {"at": 90, "runner": CLAUDE, "reader": "usage", "status": "available"},
            {"at": 90, "runner": CLAUDE, "reader": "progress", "status": "available"},
        ],
    }
    after = {
        "configured": {REPO: [CLAUDE]},
        "bindings": [{"repo": REPO, "runner": CLAUDE, "binding": "A"}],
        "complete_from": 101,
        "launches": [
            {
                "at": 200,
                "repo": REPO,
                "runner": CLAUDE,
                "binding": "A",
                "reached": "BUNDLE",
                "outcome": "pass",
            },
        ],
        "readers": [
            {"at": 990, "runner": CLAUDE, "reader": "pause", "status": "available"},
            {"at": 990, "runner": CLAUDE, "reader": "usage", "status": "available"},
            {"at": 990, "runner": CLAUDE, "reader": "progress", "status": "available"},
        ],
    }
    return before, after


def _run_compare(tmp_path: Path, name: str, before: dict, after: dict) -> dict:
    bp = _write_fixture(tmp_path, f"{name}-before.json", before)
    ap = _write_fixture(tmp_path, f"{name}-after.json", after)
    res = _run_cli(
        bp,
        "--after-evidence", str(ap),
        "--after-as-of", _utc(1000),
        "--format", "json",
        as_of=100,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_f1_switched_binding_with_truncated_after_history_cannot_recover_refused_binding(tmp_path: Path) -> None:
    before, after_same = _control_before_after()
    same = _run_compare(tmp_path, "f1-same", before, after_same)
    assert same["checklist"][CLAUDE]["status"] == "recovered"
    assert same["checklist"][CLAUDE]["declared_recovered"] is True

    _, after_switched = _control_before_after()
    after_switched["bindings"][0]["binding"] = "B"
    after_switched["launches"][0]["binding"] = "B"
    switched = _run_compare(tmp_path, "f1-switched", before, after_switched)
    item = switched["checklist"][CLAUDE]
    assert item["declared_recovered"] is False
    assert item["status"] == "still-refused"
    assert item["checks"]["accepted_on_right_binding"] is False
    assert item["next_action"]["code"] == "attended-workspace-trust"

    before_no_binding, after_switched_no_binding = _control_before_after()
    before_no_binding["bindings"] = []
    after_switched_no_binding["bindings"][0]["binding"] = "B"
    after_switched_no_binding["launches"][0]["binding"] = "B"
    switched_no_binding = _run_compare(tmp_path, "f1-switched-no-before-binding", before_no_binding, after_switched_no_binding)
    assert switched_no_binding["checklist"][CLAUDE]["declared_recovered"] is False
    assert switched_no_binding["checklist"][CLAUDE]["status"] == "still-refused"


def test_f2_missing_or_later_only_readers_prevent_declaring_recovery(tmp_path: Path) -> None:
    before, after_at_cutoff = _control_before_after()
    for obs in after_at_cutoff["readers"]:
        obs["at"] = 1000
    at_cutoff = _run_compare(tmp_path, "f2-at-cutoff", before, after_at_cutoff)
    assert at_cutoff["after"]["runners"][CLAUDE]["recovery"]["status"] == "recovered"
    assert at_cutoff["checklist"][CLAUDE]["declared_recovered"] is True

    _, after_later = _control_before_after()
    for obs in after_later["readers"]:
        obs["at"] = 1001
    later = _run_compare(tmp_path, "f2-later", before, after_later)
    assert later["after"]["runners"][CLAUDE]["evidence_quality"]["readers"] == {
        "pause": "unknown", "usage": "unknown", "progress": "unknown",
    }
    assert later["after"]["runners"][CLAUDE]["recovery"]["status"] == "unknown"
    assert later["after"]["runners"][CLAUDE]["next_action"]["code"] == "collect-missing-evidence"
    assert later["checklist"][CLAUDE]["status"] == "unverified"
    assert later["checklist"][CLAUDE]["declared_recovered"] is False
    assert later["checklist"][CLAUDE]["next_action"]["code"] == "collect-missing-evidence"

    _, after_no_progress = _control_before_after()
    after_no_progress["readers"] = [obs for obs in after_no_progress["readers"] if obs["reader"] != "progress"]
    no_progress = _run_compare(tmp_path, "f2-no-progress", before, after_no_progress)
    assert no_progress["after"]["runners"][CLAUDE]["evidence_quality"]["readers"]["progress"] == "unknown"
    assert no_progress["after"]["runners"][CLAUDE]["recovery"]["status"] == "unknown"
    assert no_progress["checklist"][CLAUDE]["status"] == "unverified"
    assert no_progress["checklist"][CLAUDE]["declared_recovered"] is False
    assert no_progress["checklist"][CLAUDE]["next_action"]["code"] == "collect-missing-evidence"


def test_f3_usage_refusal_after_only_pass_blocks_recovery(tmp_path: Path) -> None:
    before, after_later_limit = _control_before_after()
    after_later_limit["limits"] = [{"at": 300, "runner": CLAUDE, "kind": "monthly-usage"}]
    blocked = _run_compare(tmp_path, "f3-later-limit", before, after_later_limit)
    assert blocked["after"]["runners"][CLAUDE]["recovery"]["status"] == "unrecovered"
    assert blocked["after"]["runners"][CLAUDE]["next_action"]["code"] == "owner-spending-decision"
    item = blocked["checklist"][CLAUDE]
    assert item["status"] == "still-refused"
    assert item["declared_recovered"] is False
    assert item["checks"]["accepted_on_right_binding"] is False
    assert item["next_action"]["code"] == "owner-spending-decision"

    _, after_earlier_limit = _control_before_after()
    after_earlier_limit["limits"] = [{"at": 150, "runner": CLAUDE, "kind": "monthly-usage"}]
    recovered = _run_compare(tmp_path, "f3-earlier-limit", before, after_earlier_limit)
    assert recovered["after"]["runners"][CLAUDE]["recovery"]["status"] == "recovered"
    assert recovered["after"]["runners"][CLAUDE]["next_action"]["code"] == "none"
    assert recovered["checklist"][CLAUDE]["status"] == "recovered"
    assert recovered["checklist"][CLAUDE]["declared_recovered"] is True

    _, after_retained_then_limit = _control_before_after()
    after_retained_then_limit["complete_from"] = 0
    after_retained_then_limit["launches"] = before["launches"] + after_retained_then_limit["launches"]
    after_retained_then_limit["limits"] = [{"at": 300, "runner": CLAUDE, "kind": "monthly-usage"}]
    retained_blocked = _run_compare(tmp_path, "f3-retained-limit", before, after_retained_then_limit)
    assert retained_blocked["after"]["runners"][CLAUDE]["refusal"]["category"] == "monthly-usage"
    assert retained_blocked["checklist"][CLAUDE]["status"] == "still-refused"
    assert retained_blocked["checklist"][CLAUDE]["next_action"]["code"] == "owner-spending-decision"


def test_f4_unverified_without_subsequent_run_does_not_claim_verified_guidance(tmp_path: Path) -> None:
    before, after_same = _control_before_after()
    pass_80 = {
        "at": 80,
        "repo": REPO,
        "runner": CLAUDE,
        "binding": "A",
        "reached": "BUNDLE",
        "outcome": "pass",
    }
    before["launches"] = [pass_80]
    after_same["complete_from"] = 0
    after_same["launches"] = [pass_80]
    unverified = _run_compare(tmp_path, "f4-same-pass", before, after_same)
    item = unverified["checklist"][CLAUDE]
    assert item["status"] == "unverified"
    assert item["declared_recovered"] is False
    assert len(item["missing"]) == 4
    assert item["next_action"]["code"] == "await-natural-run"
    assert "verified" not in item["next_action"]["guidance"].lower()

    _, after_subsequent = _control_before_after()
    after_subsequent["complete_from"] = 0
    after_subsequent["launches"] = [pass_80, {**pass_80, "at": 101}]
    verified = _run_compare(tmp_path, "f4-subsequent-pass", before, after_subsequent)
    assert verified["checklist"][CLAUDE]["status"] == "recovered"
    assert verified["checklist"][CLAUDE]["declared_recovered"] is True
    assert verified["checklist"][CLAUDE]["next_action"]["code"] == "none"


@pytest.mark.parametrize(
    ("failure", "setup_failure", "open_action"),
    [
        ("config", "environment-unmapped", "map-qa-environment"),
        ("checkout", "base-missing", "restore-base-branch"),
    ],
)
def test_f5_historical_setup_refusal_action_is_suppressed_once_recovered(
    tmp_path: Path, failure: str, setup_failure: str, open_action: str,
) -> None:
    before, after_recovered = _control_before_after()
    refusal = {
        "at": 80,
        "repo": REPO,
        "runner": CLAUDE,
        "binding": "A",
        "failure": failure,
        "setup_failure": setup_failure,
    }
    before["launches"] = [refusal]
    after_recovered["complete_from"] = 0
    after_recovered["launches"] = [refusal, after_recovered["launches"][0]]
    recovered = _run_compare(tmp_path, f"f5-{setup_failure}-ok", before, after_recovered)
    after_runner = recovered["after"]["runners"][CLAUDE]
    assert after_runner["refusal"]["category"] == setup_failure
    assert after_runner["recovery"]["status"] == "recovered"
    assert after_runner["next_action"]["code"] == "none"
    assert recovered["before"]["runners"][CLAUDE]["next_action"]["code"] == open_action

    _, after_unknown_reader = _control_before_after()
    after_unknown_reader["complete_from"] = 0
    after_unknown_reader["launches"] = [refusal, after_unknown_reader["launches"][0]]
    after_unknown_reader["readers"] = [obs for obs in after_unknown_reader["readers"] if obs["reader"] != "progress"]
    unknown_reader = _run_compare(tmp_path, f"f5-{setup_failure}-unknown-reader", before, after_unknown_reader)
    assert unknown_reader["after"]["runners"][CLAUDE]["next_action"]["code"] == "collect-missing-evidence"


def test_f6_unknown_account_scope_on_rate_limit_escalates_to_product_owner(tmp_path: Path) -> None:
    before, after_unknown_scope = _control_before_after()
    after_unknown_scope["limits"] = [
        {
            "at": 300,
            "runner": CLAUDE,
            "kind": "rate-limit",
            "source": "provider-usage",
            "reset_at": 1500,
            "reset_window": "five-hour",
        },
    ]
    unknown_scope = _run_compare(tmp_path, "f6-unknown-scope", before, after_unknown_scope)
    after_runner = unknown_scope["after"]["runners"][CLAUDE]
    assert after_runner["scope"]["account"] == "unknown"
    assert after_runner["next_action"]["code"] == "verify-usage-reset-or-spending"
    assert after_runner["next_action"]["owner"] == "product-owner"
    assert unknown_scope["checklist"][CLAUDE]["declared_recovered"] is False
    assert unknown_scope["checklist"][CLAUDE]["next_action"]["code"] == "verify-usage-reset-or-spending"

    _, after_known_scope = _control_before_after()
    after_known_scope["limits"] = [
        {
            "at": 300,
            "runner": CLAUDE,
            "kind": "rate-limit",
            "source": "provider-usage",
            "reset_at": 1500,
            "reset_window": "five-hour",
            "account": "runner",
        },
    ]
    known_scope = _run_compare(tmp_path, "f6-known-scope", before, after_known_scope)
    assert known_scope["after"]["runners"][CLAUDE]["scope"]["account"] == "runner"
    assert known_scope["after"]["runners"][CLAUDE]["next_action"]["code"] == "wait-confirmed-reset"
    assert known_scope["after"]["runners"][CLAUDE]["next_action"]["owner"] == "host-operator"

    _, after_unknown_window = _control_before_after()
    after_unknown_window["limits"] = [
        {
            "at": 300,
            "runner": CLAUDE,
            "kind": "rate-limit",
            "source": "provider-usage",
            "reset_at": 1500,
            "account": "runner",
        },
    ]
    unknown_window = _run_compare(tmp_path, "f6-unknown-window", before, after_unknown_window)
    assert unknown_window["after"]["runners"][CLAUDE]["next_action"]["code"] == "verify-usage-reset-or-spending"
    assert unknown_window["after"]["runners"][CLAUDE]["next_action"]["owner"] == "product-owner"


def test_f7_documented_recovery_checklist_command_runs_verbatim(tmp_path: Path) -> None:
    doc = OPERATIONS_DOC.read_text(encoding="utf-8")
    subsection = doc.split("### Verify end-to-end recovery on before and after snapshots", 1)[1].split("\n##", 1)[0]
    code_block = subsection.split("```sh\n", 1)[1].split("\n```", 1)[0]
    tokens = shlex.split(code_block.replace("\\\n", " "))
    assert tokens[:2] == ["python3", "scripts/qa_setup_readout.py"]

    before, after = _control_before_after()
    before["configured"] = {"owner/repo": [CLAUDE]}
    before["bindings"][0]["repo"] = "owner/repo"
    before["launches"][0]["repo"] = "owner/repo"
    after["configured"] = {"owner/repo": [CLAUDE]}
    after["bindings"][0]["repo"] = "owner/repo"
    after["launches"][0]["repo"] = "owner/repo"
    (tmp_path / "before.json").write_text(json.dumps(before), encoding="utf-8")
    (tmp_path / "after.json").write_text(json.dumps(after), encoding="utf-8")

    argv = [str(tmp_path / arg) if arg in ("before.json", "after.json") else arg for arg in tokens[2:]]
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = cli_script.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    assert code == 0, stderr.getvalue()
    assert "QA recovery checklist (read-only)" in stdout.getvalue()


def test_f5_open_refusal_action_is_selected_by_binding_not_last_category(tmp_path: Path) -> None:
    before, after = _control_before_after()
    refusal_b = {
        "at": 140,
        "repo": REPO,
        "runner": CLAUDE,
        "binding": "B",
        "failure": "workspace-refused",
        "setup_failure": "workspace-refused",
    }
    refusal_a = {
        "at": 150,
        "repo": REPO,
        "runner": CLAUDE,
        "binding": "A",
        "failure": "config",
        "setup_failure": "environment-unmapped",
    }
    pass_a = after["launches"][0]
    after["launches"] = [refusal_b, refusal_a, pass_a]

    mixed = _run_compare(tmp_path, "f5-mixed-bindings", before, after)
    assert mixed["after"]["runners"][CLAUDE]["refusal"]["category"] == "workspace-refused"
    assert mixed["after"]["runners"][CLAUDE]["recovery"]["status"] == "unrecovered"
    assert mixed["after"]["runners"][CLAUDE]["next_action"]["code"] == "attended-workspace-trust"
    assert mixed["checklist"][CLAUDE]["status"] == "still-refused"
    assert mixed["checklist"][CLAUDE]["declared_recovered"] is False
    assert mixed["checklist"][CLAUDE]["next_action"]["code"] == "attended-workspace-trust"

    _, after_no_b = _control_before_after()
    after_no_b["launches"] = [refusal_a, pass_a]
    cleared = _run_compare(tmp_path, "f5-b-removed", before, after_no_b)
    assert cleared["after"]["runners"][CLAUDE]["recovery"]["status"] == "recovered"
    assert cleared["after"]["runners"][CLAUDE]["next_action"]["code"] == "none"
    assert cleared["checklist"][CLAUDE]["status"] == "recovered"
    assert cleared["checklist"][CLAUDE]["declared_recovered"] is True
    assert cleared["checklist"][CLAUDE]["next_action"]["code"] == "none"

    _, after_mirror = _control_before_after()
    after_mirror["launches"] = [
        {**refusal_a, "at": 140, "binding": "B"},
        {**refusal_b, "at": 150, "binding": "A"},
        pass_a,
    ]
    mirror = _run_compare(tmp_path, "f5-mirror-bindings", before, after_mirror)
    assert mirror["after"]["runners"][CLAUDE]["next_action"]["code"] == "map-qa-environment"
    assert mirror["checklist"][CLAUDE]["next_action"]["code"] == "map-qa-environment"

    before_split, after_split = _control_before_after()
    before_split["launches"] = [
        {**refusal_b, "at": 70},
        {**refusal_a, "at": 80},
    ]
    split = _run_compare(tmp_path, "f5-cross-snapshot", before_split, after_split)
    assert split["checklist"][CLAUDE]["status"] == "still-refused"
    assert split["checklist"][CLAUDE]["declared_recovered"] is False
    assert split["checklist"][CLAUDE]["next_action"]["code"] == "attended-workspace-trust"


def test_f8_known_active_cap_from_before_snapshot_blocks_settlement_at_after_cutoff(tmp_path: Path) -> None:
    def run_case(name: str, reset_at: float, *, retain_in_after: bool = False) -> dict:
        before, after = _control_before_after()
        cap = {
            "at": 80,
            "runner": CLAUDE,
            "kind": "rate-limit",
            "source": "provider-usage",
            "account": "runner",
            "reset_window": "five-hour",
            "reset_at": reset_at,
        }
        before["launches"] = []
        before["limits"] = [cap]
        after["launches"][0]["at"] = 600
        if retain_in_after:
            after["complete_from"] = 0
            after["limits"] = [cap]
        return _run_compare(tmp_path, name, before, after)["checklist"][CLAUDE]

    truncated = run_case("f8-active-truncated", 1500)
    retained = run_case("f8-active-retained", 1500, retain_in_after=True)
    assert truncated == retained
    assert truncated["status"] == "still-refused"
    assert truncated["declared_recovered"] is False
    assert truncated["checks"] == {
        "accepted_on_right_binding": True,
        "boot": True,
        "scenario_evidence": True,
        "settlement": False,
    }
    assert truncated["next_action"]["code"] == "wait-confirmed-reset"
    assert truncated["next_action"]["owner"] == "host-operator"

    future_edge = run_case("f8-boundary-1001", 1001)
    assert future_edge["declared_recovered"] is False
    assert future_edge["status"] == "still-refused"
    assert future_edge["next_action"]["code"] == "wait-confirmed-reset"

    cutoff_edge = run_case("f8-boundary-1000", 1000)
    assert cutoff_edge["declared_recovered"] is True
    assert cutoff_edge["status"] == "recovered"
    assert cutoff_edge["next_action"]["code"] == "none"

    expired = run_case("f8-expired-500", 500)
    assert expired["declared_recovered"] is True
    assert expired["status"] == "recovered"
    assert expired["next_action"]["code"] == "none"


def test_f9_expired_reset_from_before_snapshot_recomputes_action_at_after_cutoff(tmp_path: Path) -> None:
    def run_case(
        name: str,
        reset_at: float,
        *,
        kind: str = "rate-limit",
        reset_window: str = "five-hour",
        retain_in_after: bool = False,
    ) -> dict:
        before, after = _control_before_after()
        cap = {
            "at": 80,
            "runner": CLAUDE,
            "kind": kind,
            "source": "provider-usage",
            "account": "runner",
            "reset_window": reset_window,
            "reset_at": reset_at,
        }
        before["launches"] = []
        before["limits"] = [cap]
        after["launches"] = []
        if retain_in_after:
            after["complete_from"] = 0
            after["limits"] = [cap]
        return _run_compare(tmp_path, name, before, after)

    truncated = run_case("f9-expired-truncated", 500)
    retained = run_case("f9-expired-retained", 500, retain_in_after=True)
    assert truncated["before"]["runners"][CLAUDE]["next_action"]["code"] == "wait-confirmed-reset"
    assert truncated["checklist"][CLAUDE] == retained["checklist"][CLAUDE]
    assert truncated["checklist"][CLAUDE]["status"] == "still-refused"
    assert truncated["checklist"][CLAUDE]["declared_recovered"] is False
    assert truncated["checklist"][CLAUDE]["next_action"]["code"] == "verify-usage-reset-or-spending"
    assert truncated["checklist"][CLAUDE]["next_action"]["owner"] == "product-owner"

    at_cutoff = run_case("f9-boundary-1000", 1000)["checklist"][CLAUDE]
    assert at_cutoff["next_action"]["code"] == "verify-usage-reset-or-spending"
    assert at_cutoff["next_action"]["owner"] == "product-owner"

    future_edge = run_case("f9-boundary-1001", 1001)["checklist"][CLAUDE]
    assert future_edge["next_action"]["code"] == "wait-confirmed-reset"
    assert future_edge["next_action"]["owner"] == "host-operator"

    monthly = run_case("f9-monthly-expired", 500, kind="monthly-usage", reset_window="monthly")
    assert monthly["before"]["runners"][CLAUDE]["next_action"]["code"] == "wait-reset-or-owner-spending"
    assert monthly["checklist"][CLAUDE]["next_action"]["code"] == "owner-spending-decision"
    assert monthly["checklist"][CLAUDE]["next_action"]["owner"] == "product-owner"


def test_f10_known_shared_pause_from_before_snapshot_blocks_settlement_at_after_cutoff(tmp_path: Path) -> None:
    def run_case(
        name: str,
        backoff_until: float,
        *,
        retain_in_after: bool = False,
        after_has_pass: bool = True,
        runner: str = CLAUDE,
        observed_at: float = 90,
    ) -> dict:
        before, after = _control_before_after()
        row = {
            "repo": OTHER,
            "runner": runner,
            "observed_at": observed_at,
            "failures": CIRCUIT_THRESHOLD,
            "backoff_until": backoff_until,
        }
        before["launches"] = []
        before["persisted"] = [row]
        if after_has_pass:
            after["launches"][0]["at"] = 600
        else:
            after["launches"] = []
        if retain_in_after:
            after["complete_from"] = 0
            after["persisted"] = [row]
        return _run_compare(tmp_path, name, before, after)["checklist"][CLAUDE]

    truncated = run_case("f10-active-truncated", 3680)
    retained = run_case("f10-active-retained", 3680, retain_in_after=True)
    assert truncated == retained
    assert truncated["status"] == "unverified"
    assert truncated["declared_recovered"] is False
    assert truncated["checks"] == {
        "accepted_on_right_binding": True,
        "boot": True,
        "scenario_evidence": True,
        "settlement": False,
    }
    assert truncated["next_action"]["code"] == "check-shared-pause"
    assert truncated["next_action"]["owner"] == "host-operator"

    future_edge = run_case("f10-boundary-1001", 1001)
    assert future_edge["declared_recovered"] is False
    assert future_edge["checks"]["settlement"] is False
    assert future_edge["next_action"]["code"] == "check-shared-pause"

    cutoff_truncated = run_case("f10-boundary-1000-truncated", 1000)
    cutoff_retained = run_case("f10-boundary-1000-retained", 1000, retain_in_after=True)
    assert cutoff_truncated == cutoff_retained
    assert cutoff_truncated["status"] == "recovered"
    assert cutoff_truncated["declared_recovered"] is True
    assert cutoff_truncated["checks"]["settlement"] is True
    assert cutoff_truncated["next_action"]["code"] == "none"

    expired = run_case("f10-expired-500", 500)
    assert expired["declared_recovered"] is True
    assert expired["next_action"]["code"] == "none"

    no_launch_truncated = run_case("f10-no-launch-truncated", 3680, after_has_pass=False)
    no_launch_retained = run_case("f10-no-launch-retained", 3680, after_has_pass=False, retain_in_after=True)
    assert no_launch_truncated == no_launch_retained
    assert no_launch_truncated["status"] == "unverified"
    assert no_launch_truncated["next_action"]["code"] == "check-shared-pause"

    other_runner = run_case("f10-other-runner", 3680, runner=CURSOR)
    assert other_runner["status"] == "recovered"
    assert other_runner["declared_recovered"] is True

    later_only = run_case("f10-later-only-before", 3680, observed_at=105)
    assert later_only["status"] == "recovered"
    assert later_only["declared_recovered"] is True

    before_replay, after_replay = _control_before_after()
    before_replay["launches"] = []
    before_replay["runs"] = [
        {"at": 50 + idx * 10, "repo": OTHER, "runner": CLAUDE, "blocked": True}
        for idx in range(CIRCUIT_THRESHOLD)
    ]
    after_replay["launches"][0]["at"] = 600
    replay_truncated = _run_compare(tmp_path, "f10-replay-truncated", before_replay, after_replay)["checklist"][CLAUDE]
    after_replay_retained = {**after_replay, "complete_from": 0, "runs": list(before_replay["runs"])}
    replay_retained = _run_compare(tmp_path, "f10-replay-retained", before_replay, after_replay_retained)["checklist"][CLAUDE]
    assert replay_truncated == replay_retained
    assert replay_truncated["declared_recovered"] is False
    assert replay_truncated["checks"]["settlement"] is False
    assert replay_truncated["next_action"]["code"] == "check-shared-pause"


def test_unresolved_launch_pause_readout_persisted_and_replayed(tmp_path: Path) -> None:
    paused_at = T0 + (CIRCUIT_THRESHOLD - 1) * 60
    until = paused_at + CIRCUIT_BACKOFF_SECONDS
    cutoff = paused_at + 1
    readers = [
        {"at": cutoff, "runner": CLAUDE, "reader": kind, "status": "available"}
        for kind in ("pause", "usage", "progress")
    ]

    persisted_fixture = _write_fixture(
        tmp_path,
        "unresolved-persisted.json",
        {
            "configured": {REPO: [CLAUDE], OTHER: [CLAUDE]},
            "complete_from": T0 - 1,
            "persisted": [
                {
                    "observed_at": cutoff,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "failures": CIRCUIT_THRESHOLD,
                    "setup_failure": UNRESOLVED_LAUNCH_PAUSE,
                    "paused_until": until,
                    "backoff_until": None,
                },
            ],
            "readers": readers,
        },
    )

    mine_res = _run_cli(persisted_fixture, "--project", REPO, "--as-of", _utc(cutoff), "--format", "json")
    assert mine_res.returncode == 0, mine_res.stderr
    mine = json.loads(mine_res.stdout)["runners"][CLAUDE]
    assert mine["scope"] == {"pause": "project", "cause": UNRESOLVED_LAUNCH_PAUSE, "account": None}
    assert mine["pause"]["source"] == "persisted"
    assert mine["service"]["eligible"] == "no"
    assert mine["refusal"]["category"] == UNRESOLVED_LAUNCH_PAUSE
    assert mine["evidence_quality"]["status"] == "complete"
    assert mine["next_retry"]["project_pause_until"] == _utc(until)
    assert mine["next_retry"]["shared_pause_until"] is None
    assert mine["next_retry"]["earliest_eligible_at"] == _utc(until)
    assert mine["next_action"]["code"] == "reconcile-unresolved-launches"
    assert mine["next_action"]["owner"] == "host-operator"

    other_res = _run_cli(persisted_fixture, "--project", OTHER, "--as-of", _utc(cutoff), "--format", "json")
    assert other_res.returncode == 0, other_res.stderr
    other = json.loads(other_res.stdout)["runners"][CLAUDE]
    assert other["scope"] == {"pause": "none", "cause": None, "account": None}
    assert other["service"]["eligible"] == "yes"
    assert other["next_action"]["code"] == "await-natural-run"

    expired_fixture = _write_fixture(
        tmp_path,
        "unresolved-expired.json",
        {
            "configured": {REPO: [CLAUDE]},
            "persisted": [
                {
                    "observed_at": until,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "failures": CIRCUIT_THRESHOLD,
                    "setup_failure": UNRESOLVED_LAUNCH_PAUSE,
                    "paused_until": until,
                    "backoff_until": None,
                },
            ],
            "readers": [
                {"at": until, "runner": CLAUDE, "reader": kind, "status": "available"}
                for kind in ("pause", "usage", "progress")
            ],
        },
    )
    expired_res = _run_cli(expired_fixture, "--project", REPO, "--as-of", _utc(until), "--format", "json")
    assert expired_res.returncode == 0, expired_res.stderr
    expired = json.loads(expired_res.stdout)["runners"][CLAUDE]
    assert expired["scope"] == {"pause": "none", "cause": None, "account": None}
    assert expired["service"]["eligible"] == "yes"
    assert expired["next_action"]["code"] == "await-natural-run"

    replay_fixture = _write_fixture(
        tmp_path,
        "unresolved-replay.json",
        {
            "configured": {REPO: [CLAUDE], OTHER: [CLAUDE]},
            "complete_from": T0 - 1,
            "runs": [
                {
                    "at": T0 + n * 60,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "blocked": True,
                    "setup_failure": UNRESOLVED_LAUNCH_PAUSE,
                }
                for n in range(CIRCUIT_THRESHOLD)
            ],
            "readers": readers,
        },
    )
    replay_mine_res = _run_cli(replay_fixture, "--project", REPO, "--as-of", _utc(cutoff), "--format", "json")
    assert replay_mine_res.returncode == 0, replay_mine_res.stderr
    replay_mine = json.loads(replay_mine_res.stdout)["runners"][CLAUDE]
    assert replay_mine["scope"] == {"pause": "project", "cause": UNRESOLVED_LAUNCH_PAUSE, "account": None}
    assert replay_mine["pause"]["source"] == "replay"
    assert replay_mine["service"]["eligible"] == "no"
    assert replay_mine["next_action"]["code"] == "reconcile-unresolved-launches"

    replay_other_res = _run_cli(replay_fixture, "--project", OTHER, "--as-of", _utc(cutoff), "--format", "json")
    assert replay_other_res.returncode == 0, replay_other_res.stderr
    replay_other = json.loads(replay_other_res.stdout)["runners"][CLAUDE]
    assert replay_other["scope"] == {"pause": "none", "cause": None, "account": None}
    assert replay_other["service"]["eligible"] == "yes"
    assert replay_other["next_action"]["code"] == "await-natural-run"

    mixed_fixture = _write_fixture(
        tmp_path,
        "unresolved-mixed.json",
        {
            "configured": {REPO: [CLAUDE], OTHER: [CLAUDE]},
            "complete_from": T0 - 1,
            "runs": [
                {
                    "at": T0 + n * 60,
                    "repo": REPO,
                    "runner": CLAUDE,
                    "blocked": True,
                    "setup_failure": UNRESOLVED_LAUNCH_PAUSE if n < CIRCUIT_THRESHOLD - 1 else REFUSED.value,
                }
                for n in range(CIRCUIT_THRESHOLD)
            ],
            "readers": readers,
        },
    )
    mixed_mine = json.loads(
        _run_cli(mixed_fixture, "--project", REPO, "--as-of", _utc(cutoff), "--format", "json").stdout
    )["runners"][CLAUDE]
    mixed_other = json.loads(
        _run_cli(mixed_fixture, "--project", OTHER, "--as-of", _utc(cutoff), "--format", "json").stdout
    )["runners"][CLAUDE]
    assert mixed_mine["scope"] == {"pause": "shared", "cause": "untagged-failure", "account": None}
    assert mixed_mine["next_action"]["code"] == "check-shared-pause"
    assert mixed_other["scope"] == {"pause": "shared", "cause": "unknown", "account": None}
    assert mixed_other["next_action"]["code"] == "check-shared-pause"

    seed = PersistedPause(T0, REPO, CLAUDE, CIRCUIT_THRESHOLD - 1, UNRESOLVED_LAUNCH_PAUSE, None, None)
    same_family = pause_scope(
        Evidence(
            persisted=(seed,),
            runs=(RunEnd(T0 + 1, REPO, CLAUDE, blocked=True, setup_failure=UNRESOLVED_LAUNCH_PAUSE),),
            complete_from=T0,
        ),
        REPO,
        CLAUDE,
        T0 + 2,
    )
    cross_family = pause_scope(
        Evidence(
            persisted=(seed,),
            runs=(RunEnd(T0 + 1, REPO, CLAUDE, blocked=True, setup_failure=REFUSED),),
            complete_from=T0,
        ),
        REPO,
        CLAUDE,
        T0 + 2,
    )
    assert (same_family.scope, same_family.cause, same_family.project_until) == (
        "project",
        UNRESOLVED_LAUNCH_PAUSE,
        T0 + 1 + CIRCUIT_BACKOFF_SECONDS,
    )
    assert (cross_family.scope, cross_family.cause, cross_family.shared_until) == (
        "shared",
        "untagged-failure",
        T0 + 1 + CIRCUIT_BACKOFF_SECONDS,
    )

    with pytest.raises(ValueError):
        load_evidence(
            {
                "launches": [
                    {
                        "at": T0,
                        "repo": REPO,
                        "runner": CLAUDE,
                        "binding": "b1",
                        "failure": "no-reply",
                        "setup_failure": UNRESOLVED_LAUNCH_PAUSE,
                    }
                ]
            }
        )
