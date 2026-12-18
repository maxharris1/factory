import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.redact import redact
from tests.test_dashboard import add_job, make_db

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qa_provider_eval.py"
UNTIL = "1970-01-01T00:01:40Z"
CLAUDE = "claude-cloud"
CURSOR = "cursor-cloud"


def job(name, created, repo="private/repo", **fields):
    return dict({
        "id": name, "repo": repo, "ticket_id": "private-ticket", "action": "qa",
        "created_at": created, "state": "done", "finished_at": 98, "head": "private-head",
        "detail": {"runner": CLAUDE, "scope": "targeted", "pr_number": 487112},
    }, **fields)


def run(name, **fields):
    return dict({
        "job_id": name, "run_id": "run-" + name, "round": 1, "runner": CLAUDE,
        "scope": "targeted", "reason": None, "head": "private-head",
        "state": "reported", "result": "PASS", "started_at": 80, "finished_at": 97,
    }, **fields)


def lane(name, lane_id, **fields):
    return dict({
        "job_id": name, "lane_id": lane_id, "runner": CLAUDE, "kind": "head", "slice": 1,
        "attempt": 1, "started_at": 81, "finished_at": 90, "state": "reported", "reason": None,
    }, **fields)


def cli(*args, mode="export"):
    return subprocess.run([sys.executable, str(SCRIPT), mode, *args], capture_output=True)


def export(path, limit=10, source="--fixture", until=UNTIL):
    proc = cli(source, str(path), "--until", until, "--limit", str(limit), "--format", "json")
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def fixture(tmp_path, **tables):
    path = tmp_path / "private-input.json"
    path.write_text(json.dumps(tables))
    return path


def test_export_latest_per_project_at_inclusive_utc_cutoff_before_join(tmp_path):
    jobs = [
        job("private-old", 5), job("private-a", 60), job("private-b", 60, repo="PRIVATE/REPO"),
        job("private-cut", 100, state="running", finished_at=None),
        job("private-review", 99, action="review"), job("private-future", 101),
        job("private-elsewhere", 1, repo="private/second", state="cancelled"),
    ]
    runs = [run("private-a"), run("private-b", result="FAIL")]
    path = fixture(tmp_path, jobs=jobs, qa_runs=runs, qa_lanes=[lane("private-a", "excluded")])
    data = export(path, limit=2)
    assert [(j["project"], j["state"], j["result"]) for j in data["jobs"]] == [
        (1, "open", None), (1, "reported", "FAIL"), (2, "cancelled", None),
    ]
    assert data["zero_lane_jobs"] == 3
    assert data["jobs"][0]["pr_cluster"] == data["jobs"][1]["pr_cluster"]
    assert data["jobs"][1]["pr_cluster"] != data["jobs"][2]["pr_cluster"]
    assert export(fixture(tmp_path, jobs=jobs[::-1], qa_runs=runs[::-1]), limit=2) == data


def test_export_cohorts_keep_assignment_across_redirects_mixed_and_unserved_jobs(tmp_path):
    decision = {"selected": {"runner": CURSOR}, "unit": "private/repo#487112"}
    jobs = [
        job("draw", 76, detail={"assignment": decision, "runner": CLAUDE}),
        job("mixed", 75), job("legacy", 74), job("empty", 73),
    ]
    runs = [run("draw"), run("mixed", runner=CURSOR), run("legacy", runner=CURSOR)]
    lanes = [
        lane("draw", "one", agent_id="one"), lane("mixed", "two", agent_id="two"),
        lane("mixed", "three", slice=2, runner=CURSOR, agent_id="three"),
    ]
    data = export(fixture(tmp_path, jobs=jobs, qa_runs=runs, qa_lanes=lanes))
    assert data["assigned"] == {CURSOR: 1, CLAUDE: 3}
    assert data["served"] == {CLAUDE: 1, "mixed": 1, "unknown": 1, "unserved": 1}
    assert data["transitions"] == {CURSOR: {CLAUDE: 1}, CLAUDE: {"mixed": 1, "unknown": 1, "unserved": 1}}
    assert [j["fallback"] for j in data["jobs"]] == [True, True, False, False]
    assert data["jobs"][2]["result"] == "PASS"
    assert data["jobs"][0]["assignment_source"] == "allocation"
    assert data["jobs"][2]["assignment_source"] == "legacy-unallocated"
    assert data["jobs"][3]["state"] == "unreported"


def test_reconcile_attempts_head_base_retries_and_late_finishes(tmp_path):
    jobs = [job("early", 70), job("late", 75, finished_at=102)]
    runs = [run("early"), run("late", finished_at=101)]
    lanes = [
        lane("early", "timeout", state="timed-out", reason="no-result-in-time"),
        lane("early", "retry", attempt=2, started_at=91, finished_at=97),
        lane("late", "base", kind="regression", state="gap", reason="handover-ended"),
        lane("late", "check", kind="base-check", state="cancelled", slice=2),
        lane("late", "active", started_at=100, finished_at=101, slice=3, agent_id="private-agent"),
        lane("late", "unknown", state="timed-out", reason="unrecognized", slice=4),
        lane("late", "future", started_at=101, finished_at=102, slice=5, runner=CURSOR),
    ]
    data = export(fixture(tmp_path, jobs=jobs, qa_runs=runs, qa_lanes=lanes))
    assert data["reconciled"] and data["attempts"] == {"head": 4, "base": 2}
    assert sum(len(j["attempts"]) for j in data["jobs"]) == 6
    late, early = data["jobs"]
    assert (late["state"], late["result"], late["served"]) == ("open", None, CLAUDE)
    assert early["result"] == "PASS"
    groups = {g["kind"]: g for g in data["lane_health"]}
    head = groups["head"]
    assert (head["lanes"], head["attempts"], head["retries"]) == (3, 4, 1)
    assert head["attempt_outcomes"] == {"no-result": 1, "product": 1, "active": 1, "unknown": 1}
    assert head["attempt_seconds"] == {"no-result": 9, "product": 6}
    assert groups["regression"]["attempt_outcomes"] == {"missing-handover": 1}
    assert groups["base-check"]["attempt_outcomes"] == {"cancelled": 1}


def test_export_supersession_is_frozen_and_independent_of_result(tmp_path):
    jobs = [job("old", 50), job("new", 60, head="other"), job("next", 101, head="future"),
            job("stale", 70, ticket_id="second", detail={})]
    runs = [run("old"), run("new"), run("stale", state="stale", result=None)]
    data = export(fixture(tmp_path, jobs=jobs, qa_runs=runs))
    assert [(j["superseded"], j["result"]) for j in data["jobs"]] == [
        (True, None), (False, "PASS"), (True, "PASS"),
    ]


@pytest.mark.parametrize("reason", ["rerun-qa", "rerun-qa:carried:private", "env-retry", "resumed-qa"])
def test_export_dates_replacement_independently_of_report(tmp_path, reason):
    original = job("a", 50, finished_at=58)
    result = "BLOCKED" if reason == "resumed-qa" else "PASS"
    report = run("a", started_at=50, finished_at=58, result=result)
    before = export(fixture(tmp_path, jobs=[original], qa_runs=[report]))
    report.update(state="cancelled", reason=reason)
    replacement = job("b", 150, state="queued", finished_at=None)
    jobs = [original, replacement]
    assert export(fixture(tmp_path, jobs=jobs, qa_runs=[report])) == before
    replacement["created_at"] = 100
    data = export(fixture(tmp_path, jobs=jobs, qa_runs=[report]))
    new, old = data["jobs"]
    assert new["state"] == "open"
    assert (old["state"], old["result"], old["superseded"]) == ("reported", result, True)


def test_export_unknown_replacement_and_true_cancellation(tmp_path):
    jobs = [job("a", 50), job("b", 70), job("other", 80, ticket_id="other")]
    runs = [
        run("a", started_at=50, finished_at=58, state="cancelled", reason="resumed-qa", result="BLOCKED"),
        run("b", arm="shootout", state="cancelled", reason="job-cancelled", result=None),
        run("other", state="cancelled", reason="env-retry", finished_at=None),
    ]
    undated, cancelled, original = export(fixture(tmp_path, jobs=jobs, qa_runs=runs))["jobs"]
    assert (undated["state"], undated["result"], undated["superseded"]) == ("unknown", None, None)
    assert (cancelled["state"], cancelled["result"]) == ("cancelled", None)
    assert (original["state"], original["result"], original["superseded"]) == ("reported", "BLOCKED", None)


def test_export_launch_evidence_and_unknown_acceptance(tmp_path):
    lanes = [
        lane("pending", "p", state="pending", finished_at=None),
        lane("launch", "l", state="launching", launch_called_at=90, finished_at=None),
        lane("refused", "r", state="gap", reason="launch-failed:LaunchFailed", launch_called_at=83, runner=CURSOR),
        lane("timeout", "t", state="timed-out", agent_id="private-session", reason="no-result-in-time"),
        lane("missing", "m", state="timed-out", agent_id="  ", reason="no-result-in-time"),
        lane("no-proof", "n", runner=CURSOR),
    ]
    jobs = [job(row["job_id"], 70 - n) for n, row in enumerate(lanes)]
    path = fixture(tmp_path, jobs=jobs, qa_runs=[run("no-proof", result="FAIL")], qa_lanes=lanes)
    before = path.read_bytes()
    data = export(path)
    assert data["assigned"] == {CLAUDE: 6}
    assert data["served"] == {"unserved": 3, CLAUDE: 1, "unknown": 2}
    assert data["transitions"] == {CLAUDE: data["served"]}
    assert data["attempts"] == {"head": 6, "base": 0} and data["reconciled"]
    assert not any(j["fallback"] for j in data["jobs"])
    assert [j["attempts"][0]["accepted"] for j in data["jobs"]] == [False, False, False, True, None, None]
    assert data["jobs"][-1]["result"] == "FAIL"
    assert path.read_bytes() == before and "private" not in json.dumps(data)


@pytest.mark.parametrize("scenario", ["pending", "launching", "refused", "fallback-refused", "fallback", "timeout"])
def test_export_worker_service(tmp_path, scenario):
    from lib.qa_runners import LaunchFailed, UsageLimit
    from tests.test_qa_cloud import Lab

    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE, CURSOR))
    lab.enqueue(ids=1)
    if scenario == "refused":
        lab.fakes[CLAUDE].launch_errors.append(LaunchFailed("bad image"))
    elif scenario in ("fallback", "fallback-refused"):
        lab.fakes[CLAUDE].launch_errors.append(UsageLimit("limit"))
        if scenario == "fallback-refused":
            lab.fakes[CURSOR].launch_errors.append(LaunchFailed("bad image"))
    elif scenario == "timeout":
        lab.silent.add((0, 1))
    if scenario == "launching":
        lab.worker._claim()
    elif scenario != "pending":
        lab.tick(12 if scenario == "timeout" else 3)
    until = datetime.fromtimestamp(lab.run.now[0], timezone.utc).isoformat()
    data = export(lab.run.queue.path, source="--db", until=until)
    expected = {"fallback": CURSOR, "timeout": CLAUDE}.get(scenario, "unserved")
    assert data["transitions"] == {CLAUDE: {expected: 1}}
    assert data["attempts"] == {"head": int(scenario != "pending"), "base": 0} and data["reconciled"]
    row, = data["jobs"]
    assert row["fallback"] == (scenario == "fallback")
    if scenario == "pending":
        assert row["attempts"] == [] and row["state"] == "open"
        return
    attempt, = row["attempts"]
    assert attempt["state"] == {
        "launching": "launching", "refused": "gap", "fallback-refused": "gap",
        "fallback": "reported", "timeout": "timed-out",
    }[scenario]
    assert attempt["runner"] == (CURSOR if scenario.startswith("fallback") else CLAUDE)
    assert attempt["launch_observed"] == (scenario != "launching")
    assert attempt["accepted"] == (scenario in ("fallback", "timeout"))


def test_export_future_launch_outcomes_cannot_establish_acceptance(tmp_path):
    jobs = [job("a", 50, state="running", finished_at=None)]
    attempt = lane("a", "l", state="launching", launch_called_at=81, finished_at=None)
    before = export(fixture(tmp_path, jobs=jobs, qa_lanes=[attempt]))
    for outcome in (
        dict(state="gap", reason="launch-failed:LaunchFailed", finished_at=110),
        dict(state="running", started_at=110, agent_id="private-agent"),
    ):
        assert export(fixture(tmp_path, jobs=jobs, qa_lanes=[attempt | outcome])) == before


def test_export_missing_acceptance_on_second_runner_keeps_report_unattributed(tmp_path):
    lanes = [lane("a", "first", agent_id="private-agent"), lane("a", "second", runner=CURSOR, slice=2)]
    data = export(fixture(tmp_path, jobs=[job("a", 50)], qa_runs=[run("a")], qa_lanes=lanes))
    row, = data["jobs"]
    assert (row["served"], row["result"], row["fallback"]) == ("unknown", "PASS", False)
    assert [a["accepted"] for a in row["attempts"]] == [True, None]


def test_export_future_finish_without_launch_history_leaves_service_unknown(tmp_path):
    path = fixture(tmp_path, jobs=[job("a", 50, finished_at=111)], qa_runs=[run("a", finished_at=110)],
                   qa_lanes=[lane("a", "l", finished_at=109)])
    row, = export(path)["jobs"]
    assert (row["state"], row["result"], row["served"]) == ("open", None, "unknown")
    assert row["attempts"][0]["accepted"] is None


def test_export_head_and_base_service_ignore_future_evidence(tmp_path):
    jobs = [job("both", 70), job("head", 60)]
    lanes = [
        lane("both", "a", agent_id="private-a"),
        lane("both", "b", kind="regression", runner=CURSOR, agent_id="private-b"),
        lane("head", "c", agent_id="private-c"),
        lane("head", "d", kind="base-check", runner=CURSOR, state="gap", reason="launch-failed:LaunchFailed"),
        lane("head", "e", runner=CURSOR, started_at=101, finished_at=120, agent_id="private-e"),
    ]
    data = export(fixture(tmp_path, jobs=jobs, qa_lanes=lanes))
    assert data["attempts"] == {"head": 2, "base": 2} and data["reconciled"]
    assert data["transitions"] == {CLAUDE: {"mixed": 1, CLAUDE: 1}}
    assert [(j["head_served"], j["base_served"], j["fallback"]) for j in data["jobs"]] == [
        (CLAUDE, CURSOR, True), (CLAUDE, "unserved", False),
    ]


def test_export_allowlist_redacts_even_in_visible_fields_and_cli_errors(tmp_path):
    secret = "private-log https://private.example/session jane@example.com"
    payload = {"assignment": {"selected": {"runner": "private-label"}}, "live": [secret], "scope": secret}
    path = fixture(tmp_path, jobs=[job("private-id", 10, detail=payload, claim_token_hash=secret)],
                   qa_runs=[run("private-id", result=secret, comment_id=secret, evidence_dir=secret)],
                   qa_lanes=[lane("private-id", "private-lane", runner=secret, agent_url=secret,
                                  agent_id=secret, pack_keys=secret, reason=secret)])
    data = export(path)
    assert data["assigned"] == data["served"] == {"unknown": 1}
    assert data["jobs"][0]["result"] is None
    encoded = json.dumps(data)
    assert redact(encoded) == encoded
    for forbidden in ("private", "487112", "example", "agent_id", "comment_id", "claim_token_hash", "live"):
        assert forbidden not in encoded
    path.write_text(secret)
    proc = cli("--fixture", str(path), "--until", UNTIL)
    assert proc.returncode and not proc.stdout and b"private" not in proc.stderr


@pytest.mark.parametrize("until,limit", [("1970-01-01T00:01:40", 1), ("1970-01-01T01:01:40+01:00", 1), (UNTIL, 0)])
def test_export_rejects_unfrozen_selection(tmp_path, until, limit):
    proc = cli("--fixture", str(fixture(tmp_path, jobs=[])), "--until", until, "--limit", str(limit))
    assert proc.returncode == 2 and not proc.stdout


@pytest.mark.parametrize("wal", [False, True])
def test_export_sqlite_matches_fixture_without_touching_source(tmp_path, wal):
    tables = {"jobs": [job("selected", 70)], "qa_runs": [run("selected")],
              "qa_lanes": [lane("selected", "first", runner=CURSOR, agent_id="private-agent")]}
    path = tmp_path / "private snapshot #1.db"
    expected = export(fixture(tmp_path, **tables))
    make_db(path)
    tables["jobs"][0].update(dedupe_key="private", recipient="qa", source_comment_id="private",
                             timeout_seconds=900, generation=1, attempt=1, last_activity_at=98)
    tables["qa_runs"][0].update(repo="private/repo", ticket_id="private-ticket", arm="primary")
    tables["qa_lanes"][0].update(run_id="run-selected", lane_no=1, scenarios="[]",
                                commit_sha="private-head", base_commit="private-base")
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL" if wal else "PRAGMA journal_mode=DELETE")
        for table, (row,) in tables.items():
            values = [json.dumps(v) if isinstance(v, dict) else v for v in row.values()]
            db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", values)
        db.commit()
        if wal:
            assert Path(f"{path}-wal").stat().st_size > 0

        def snapshot():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}

        before = snapshot()
        assert export(path, source="--db") == expected
        assert snapshot() == before

        db.execute("UPDATE qa_runs SET state = 'cancelled', reason = 'rerun-qa'")
        add_job(db, "later", action="qa", recipient="qa", repo="private/repo", ticket_id="private-ticket",
                created_at=150)
        db.execute("UPDATE jobs SET head = 'private-head' WHERE id = 'later'")
        db.commit()
        before = snapshot()
        assert export(path, source="--db") == expected
        assert snapshot() == before


def test_export_late_run_transitions_and_superseded_cancellations(tmp_path):
    jobs = [job("cancel", 75), job("late", 70), job("round", 60), job("prior", 50)]
    runs = [
        run("cancel", state="cancelled", reason="new-head", result=None),
        run("late", state="stale", reason="head-moved", finished_at=101, result=None),
        run("round", round=2), run("prior"),
    ]
    data = export(fixture(tmp_path, jobs=jobs, qa_runs=runs))
    assert [(j["state"], j["superseded"]) for j in data["jobs"]] == [
        ("cancelled", True), ("open", False), ("reported", False), ("reported", True),
    ]


def test_export_fails_closed_on_duplicate_physical_attempt(tmp_path):
    duplicate = lane("selected", "private-lane")
    path = fixture(tmp_path, jobs=[job("selected", 10)], qa_lanes=[duplicate, duplicate])
    proc = cli("--fixture", str(path), "--until", UNTIL)
    assert proc.returncode == 2 and not proc.stdout and b"private" not in proc.stderr


def _case(
    qa_id="qa-1",
    *,
    criterion="ac-1",
    steps="Open /dashboard and click Save",
    passes="Banner shows Saved",
    pack="pack-a",
    saves=("after.png", "before.png"),
    target=None,
):
    from lib.qa_provider_eval import ImmutableScenarioCase

    return ImmutableScenarioCase(
        id=qa_id,
        criterion=criterion,
        steps=steps,
        passes=passes,
        pack=pack,
        saves=saves,
        target=target,
    )


def _rules(
    *,
    scope="targeted",
    regression=(),
    new=(),
    require_clean_audit=True,
    exploration_policy=None,
):
    from lib.qa_provider_eval import GradingRules

    return GradingRules(
        scope=scope,
        regression=regression,
        new=new,
        require_clean_audit=require_clean_audit,
        exploration_policy=exploration_policy,
    )


def _candidate(
    *,
    repo="org/app",
    ticket_id="101",
    head="a" * 40,
    base_commit="b" * 40,
    runner=CLAUDE,
    arm="primary",
    round=1,
    attempt=1,
    result="PASS",
    state="reported",
    scenario_ids=None,
    cases=None,
    grading_rules=None,
    truth_result=None,
    ruling=None,
    ruled_by=None,
    **fields,
):
    from lib.qa_provider_eval import MatchCandidate

    return MatchCandidate(
        repo=repo,
        ticket_id=ticket_id,
        head=head,
        base_commit=base_commit,
        runner=runner,
        arm=arm,
        round=round,
        attempt=attempt,
        result=result,
        state=state,
        scenario_ids=scenario_ids,
        cases=cases,
        grading_rules=grading_rules,
        truth_result=truth_result,
        ruling=ruling,
        ruled_by=ruled_by,
        **fields,
    )


def test_matched_equivalence_rejects_two_empty_scenario_lists_and_keeps_coverage():
    from lib.qa_provider_eval import compare_matched_pairs, scenario_bundle_hash, verify_matched_pair

    with pytest.raises(ValueError):
        scenario_bundle_hash(())

    primary = _candidate(
        runner=CLAUDE, arm="primary", scenario_ids=(), cases=(),
        grading_rules=_rules(), truth_result="PASS",
    )
    shootout = _candidate(
        runner=CURSOR, arm="shootout", scenario_ids=(), cases=(),
        grading_rules=_rules(), truth_result="PASS",
    )

    verification = verify_matched_pair(primary, shootout)
    assert not verification.matched
    assert verification.reason == "empty-scenarios"
    assert verification.case_bundle_hash is None
    assert not verification.primary_verifiable and not verification.shootout_verifiable

    report = compare_matched_pairs([primary, shootout])
    assert report.coverage_runs == 2
    assert report.coverage_by_runner == {CLAUDE: 1, CURSOR: 1}
    assert report.verifiable_runs == 0
    assert report.unverifiable_runs == 2
    assert report.unverifiable_by_runner == {CLAUDE: 1, CURSOR: 1}
    assert report.comparable_pairs == 0
    assert report.agreed_pairs == 0
    assert report.disagreed_pairs == 0
    assert report.matched_agreement_rate is None
    assert report.matched_accuracy_by_runner == {}
    assert report.excluded["empty-scenarios"] == 2
    assert sum(report.excluded.values()) == 2


def test_matched_equivalence_rejects_same_qa_id_with_different_pass_test():
    from lib.qa_provider_eval import compare_matched_pairs, verify_matched_pair

    primary = _candidate(
        runner=CLAUDE, arm="primary",
        scenario_ids=("qa-1",),
        cases=(_case("qa-1", passes="Toast shows Saved"),),
        grading_rules=_rules(),
        truth_result="PASS",
    )
    shootout = _candidate(
        runner=CURSOR, arm="shootout",
        scenario_ids=("qa-1",),
        cases=(_case("qa-1", passes="Toast shows Queued"),),
        grading_rules=_rules(),
        truth_result="PASS",
    )

    verification = verify_matched_pair(primary, shootout)
    assert not verification.matched
    assert verification.reason == "mismatched-scenario-definition"
    assert verification.case_bundle_hash is None
    assert verification.grading_rules_hash is not None
    assert verification.primary_verifiable and verification.shootout_verifiable

    report = compare_matched_pairs([primary, shootout])
    assert report.coverage_runs == 2
    assert report.verifiable_runs == 2
    assert report.unverifiable_runs == 0
    assert report.comparable_pairs == 0
    assert report.matched_agreement_rate is None
    assert report.matched_accuracy_by_runner == {}
    assert report.excluded["mismatched-scenario-definition"] == 2


@pytest.mark.parametrize(
    "override",
    [
        {"criterion": "ac-2"},
        {"steps": "Open /settings and click Save"},
        {"pack": "pack-b"},
        {"saves": ("after.png",)},
        {"target": {"board": "home", "state": "archived"}},
    ],
)
def test_matched_equivalence_rejects_same_qa_id_with_any_case_field_difference(override):
    from lib.qa_provider_eval import verify_matched_pair

    base_target = {"board": "home", "state": "active"}
    primary = _candidate(
        runner=CLAUDE, arm="primary",
        cases=(_case("qa-1", target=base_target),),
        grading_rules=_rules(),
    )
    kwargs = {"target": base_target, **override}
    shootout = _candidate(
        runner=CURSOR, arm="shootout",
        cases=(_case("qa-1", **kwargs),),
        grading_rules=_rules(),
    )
    verification = verify_matched_pair(primary, shootout)
    assert not verification.matched
    assert verification.reason == "mismatched-scenario-definition"


def test_matched_equivalence_accepts_reordered_equivalent_scenarios_and_rules():
    from lib.qa_provider_eval import compare_matched_pairs, scenario_bundle_hash, verify_matched_pair

    case_a1 = _case(
        "qa-1", criterion="ac-1", steps="Open home", passes="Hero renders",
        saves=("z.png", "a.png"), target={"z": 1, "a": {"k2": True, "k1": [1, 2]}},
    )
    case_a2 = _case(
        "qa-2", criterion="ac-2", steps="Submit form", passes="Row persists",
        pack=None, saves=(),
    )
    case_b1 = _case(
        "qa-1", criterion="ac-1", steps="Open home", passes="Hero renders",
        saves=("a.png", "z.png"), target={"a": {"k1": [1, 2], "k2": True}, "z": 1},
    )
    case_b2 = _case(
        "qa-2", criterion="ac-2", steps="Submit form", passes="Row persists",
        pack=None, saves=(),
    )

    assert scenario_bundle_hash((case_a1, case_a2)) == scenario_bundle_hash((case_b2, case_b1))

    rules_a = _rules(
        scope="full",
        regression=("qa-2", "qa-1"),
        new=(),
        require_clean_audit=True,
        exploration_policy={"minutes": 1, "actions": 2, "scenarios": ["qa-2", "qa-1"]},
    )
    rules_b = _rules(
        scope="full",
        regression=("qa-1", "qa-2"),
        new=(),
        require_clean_audit=True,
        exploration_policy={"scenarios": ["qa-1", "qa-2"], "actions": 2, "minutes": 1},
    )
    assert rules_a.fingerprint() == rules_b.fingerprint()

    primary = _candidate(
        runner=CLAUDE, arm="primary", result="PASS",
        scenario_ids=("qa-1", "qa-2"), cases=(case_a1, case_a2),
        grading_rules=rules_a, truth_result="PASS",
    )
    shootout = _candidate(
        runner=CURSOR, arm="shootout", result="FAIL",
        scenario_ids=("qa-2", "qa-1"), cases=(case_b2, case_b1),
        grading_rules=rules_b, truth_result="PASS",
    )

    verification = verify_matched_pair(primary, shootout)
    assert verification.matched
    assert verification.reason is None
    assert verification.case_bundle_hash == scenario_bundle_hash((case_a1, case_a2))
    assert verification.grading_rules_hash == rules_a.fingerprint()

    report = compare_matched_pairs([primary, shootout])
    assert report.coverage_runs == 2
    assert report.verifiable_runs == 2
    assert report.unverifiable_runs == 0
    assert report.comparable_pairs == 1
    assert report.agreed_pairs == 0
    assert report.disagreed_pairs == 1
    assert report.matched_agreement_rate == 0.0
    assert report.matched_accuracy_by_runner[CLAUDE].correct == 1
    assert report.matched_accuracy_by_runner[CLAUDE].scored == 1
    assert report.matched_accuracy_by_runner[CLAUDE].accuracy == 1.0
    assert report.matched_accuracy_by_runner[CURSOR].correct == 0
    assert report.matched_accuracy_by_runner[CURSOR].scored == 1
    assert report.matched_accuracy_by_runner[CURSOR].accuracy == 0.0
    assert sum(report.excluded.values()) == 0


def test_matched_equivalence_excludes_legacy_ids_without_immutable_definitions_from_accuracy():
    from lib.qa_provider_eval import compare_matched_pairs, verify_matched_pair

    legacy_primary = _candidate(
        ticket_id="201", runner=CLAUDE, arm="primary", result="PASS",
        scenario_ids=("qa-1",), cases=None, grading_rules=_rules(),
        ruling="right", ruled_by="maxharris1",
    )
    legacy_shootout = _candidate(
        ticket_id="201", runner=CURSOR, arm="shootout", result="PASS",
        scenario_ids=("qa-1",), cases=None, grading_rules=_rules(),
        ruling="right", ruled_by="maxharris1",
    )

    partial_primary = _candidate(
        ticket_id="202", runner=CLAUDE, arm="primary", result="PASS",
        scenario_ids=("qa-1", "qa-2"), cases=(_case("qa-1"),), grading_rules=_rules(),
        truth_result="PASS",
    )
    partial_shootout = _candidate(
        ticket_id="202", runner=CURSOR, arm="shootout", result="PASS",
        scenario_ids=("qa-1", "qa-2"), cases=(_case("qa-1"), _case("qa-2")), grading_rules=_rules(),
        truth_result="PASS",
    )

    verified_primary = _candidate(
        ticket_id="203", runner=CLAUDE, arm="primary", result="PASS",
        scenario_ids=("qa-1",), cases=(_case("qa-1"),), grading_rules=_rules(),
        truth_result="FAIL",
    )
    verified_shootout = _candidate(
        ticket_id="203", runner=CURSOR, arm="shootout", result="FAIL",
        scenario_ids=("qa-1",), cases=(_case("qa-1"),), grading_rules=_rules(),
        truth_result="FAIL",
    )

    v_legacy = verify_matched_pair(legacy_primary, legacy_shootout)
    assert not v_legacy.matched and v_legacy.reason == "unverifiable-legacy-case"
    assert not v_legacy.primary_verifiable and not v_legacy.shootout_verifiable

    v_partial = verify_matched_pair(partial_primary, partial_shootout)
    assert not v_partial.matched and v_partial.reason == "unverifiable-legacy-case"
    assert not v_partial.primary_verifiable and v_partial.shootout_verifiable

    report = compare_matched_pairs([
        legacy_primary, legacy_shootout,
        partial_primary, partial_shootout,
        verified_primary, verified_shootout,
    ])
    assert report.coverage_runs == 6
    assert report.coverage_by_runner == {CLAUDE: 3, CURSOR: 3}
    assert report.verifiable_runs == 3
    assert report.unverifiable_runs == 3
    assert report.unverifiable_by_runner == {CLAUDE: 2, CURSOR: 1}
    assert report.comparable_pairs == 1
    assert report.agreed_pairs == 0
    assert report.disagreed_pairs == 1
    assert report.matched_agreement_rate == 0.0
    assert report.excluded["unverifiable-legacy-case"] == 4
    assert 2 * report.comparable_pairs + sum(report.excluded.values()) == report.coverage_runs
    assert report.matched_accuracy_by_runner[CLAUDE].scored == 1
    assert report.matched_accuracy_by_runner[CLAUDE].correct == 0
    assert report.matched_accuracy_by_runner[CURSOR].scored == 1
    assert report.matched_accuracy_by_runner[CURSOR].correct == 1


@pytest.mark.parametrize(
    "other_rules",
    [
        {"scope": "full"},
        {"regression": ("qa-1",)},
        {"new": ("qa-1",)},
        {"require_clean_audit": False},
        {"exploration_policy": {"minutes": 1, "actions": 2, "scenarios": ["qa-1"]}},
    ],
)
def test_matched_equivalence_requires_equivalent_grading_rules(other_rules):
    from lib.qa_provider_eval import compare_matched_pairs, verify_matched_pair

    primary = _candidate(
        runner=CLAUDE, arm="primary", cases=(_case("qa-1"),), grading_rules=_rules(),
    )
    shootout = _candidate(
        runner=CURSOR, arm="shootout", cases=(_case("qa-1"),), grading_rules=_rules(**other_rules),
    )
    verification = verify_matched_pair(primary, shootout)
    assert not verification.matched
    assert verification.reason == "mismatched-grading-rules"
    assert verification.case_bundle_hash is not None
    assert verification.grading_rules_hash is None

    report = compare_matched_pairs([primary, shootout])
    assert report.comparable_pairs == 0
    assert report.excluded["mismatched-grading-rules"] == 2
    assert report.coverage_runs == 2


def test_matched_equivalence_excludes_missing_grading_rules_and_keeps_coverage():
    from lib.qa_provider_eval import compare_matched_pairs, verify_matched_pair

    primary = _candidate(runner=CLAUDE, arm="primary", cases=(_case("qa-1"),), grading_rules=None)
    shootout = _candidate(runner=CURSOR, arm="shootout", cases=(_case("qa-1"),), grading_rules=_rules())
    verification = verify_matched_pair(primary, shootout)
    assert not verification.matched
    assert verification.reason == "missing-grading-rules"
    assert not verification.primary_verifiable and verification.shootout_verifiable

    report = compare_matched_pairs([primary, shootout])
    assert report.coverage_runs == 2
    assert report.verifiable_runs == 1
    assert report.unverifiable_runs == 1
    assert report.comparable_pairs == 0
    assert report.excluded["missing-grading-rules"] == 2


def test_matched_equivalence_preserves_5902_controls_and_conservation():
    from lib.qa_provider_eval import compare_matched_pairs

    cases = (_case("qa-1"),)
    rules = _rules()
    candidates = [
        _candidate(ticket_id="1", runner=CLAUDE, arm="primary", cases=cases, grading_rules=rules),
        _candidate(ticket_id="1", runner=CLAUDE.upper(), arm="shootout", cases=cases, grading_rules=rules),
        _candidate(ticket_id="2", runner=CLAUDE, arm="primary", result="BLOCKED", cases=cases, grading_rules=rules),
        _candidate(ticket_id="2", runner=CURSOR, arm="shootout", result="BLOCKED", cases=cases, grading_rules=rules),
        _candidate(ticket_id="3", runner=CLAUDE, arm="primary", attempt=2, cases=cases, grading_rules=rules),
        _candidate(ticket_id="3", runner=CURSOR, arm="shootout", attempt=1, cases=cases, grading_rules=rules),
        _candidate(ticket_id="4", runner=CLAUDE, arm="primary", base_commit="c" * 40, cases=cases, grading_rules=rules),
        _candidate(ticket_id="4", runner=CURSOR, arm="shootout", base_commit="d" * 40, cases=cases, grading_rules=rules),
        _candidate(ticket_id="5", runner=CLAUDE, arm="primary", cases=cases, grading_rules=rules),
        _candidate(ticket_id="6", runner=CLAUDE, arm="primary", cases=cases, grading_rules=rules),
        _candidate(ticket_id="6", runner=CLAUDE, arm="primary", cases=cases, grading_rules=rules),
        _candidate(ticket_id="6", runner=CURSOR, arm="shootout", cases=cases, grading_rules=rules),
        _candidate(ticket_id="7", runner=CLAUDE, arm="primary", round=None, cases=cases, grading_rules=rules),
    ]

    report = compare_matched_pairs(candidates)
    assert report.comparable_pairs == 0
    assert report.coverage_runs == len(candidates)
    assert report.excluded["same-runner"] == 2
    assert report.excluded["incomplete-result"] == 2
    assert report.excluded["mismatched-identity"] == 4
    assert report.excluded["missing-counterpart"] == 1
    assert report.excluded["ambiguous-arms"] == 3
    assert report.excluded["insufficient-identity"] == 1
    assert sum(report.excluded.values()) == report.coverage_runs


def test_candidate_from_rows_and_immutability_and_truth_independence():
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs

    live_one = {
        "id": "qa-1", "criterion": "ac-1", "steps": "Visit /", "passes": "Title is Home",
        "pack": "p1", "saves": ["b.png", "a.png"], "target": {"board": "main"},
    }
    live_two = {
        "id": "qa-2", "criterion": "ac-2", "steps": "Click login", "passes": "Form opens",
        "pack": None, "saves": [],
    }
    p_job = job("j1", 50, detail={
        "scope": "targeted", "runner": CLAUDE, "arm": "primary", "base_commit": "0" * 40,
        "scenarios": ["qa-1", "qa-2"], "live": [live_one, live_two],
        "regression": ["qa-2"], "new": ["qa-1"],
    })
    p_run = run("j1", repo="private/repo", ticket_id="t1", arm="primary", attempt=1,
                runner=CLAUDE, result="PASS", ruling="right", ruled_by=CLAUDE)
    s_job = job("j2", 51, detail=json.dumps({
        "scope": "targeted", "runner": CURSOR, "arm": "shootout", "base_commit": "0" * 40,
        "scenarios": ["qa-2", "qa-1"], "live": [live_two, live_one],
        "regression": ["qa-2"], "new": ["qa-1"],
    }))
    s_run = run("j2", repo="private/repo", ticket_id="t1", arm="shootout", attempt=1,
                runner=CURSOR, result="PASS", ruling="right", ruled_by="maxharris1")

    legacy_job = job("j3", 52, detail={
        "scope": "targeted", "runner": CLAUDE, "arm": "primary", "base_commit": "0" * 40,
        "scenarios": ["qa-1"], "regression": [], "new": [],
    })
    legacy_run = run("j3", repo="private/repo", ticket_id="t2", arm="primary", attempt=1,
                     runner=CLAUDE, result="PASS", ruling="right", ruled_by="maxharris1")

    empty_job = job("j4", 53, detail={
        "scope": "targeted", "runner": CURSOR, "arm": "shootout", "base_commit": "0" * 40,
        "scenarios": [], "live": [], "regression": [], "new": [],
    })
    empty_run = run("j4", repo="private/repo", ticket_id="t3", arm="shootout", attempt=1,
                    runner=CURSOR, result="PASS")

    c_primary = candidate_from_rows(p_job, p_run)
    c_shootout = candidate_from_rows(s_job, s_run)
    c_legacy = candidate_from_rows(legacy_job, legacy_run)
    c_empty = candidate_from_rows(empty_job, empty_run)

    with pytest.raises(TypeError):
        c_primary.cases[0].target["board"] = "mutated"

    report = compare_matched_pairs([c_primary, c_shootout, c_legacy, c_empty])
    assert report.coverage_runs == 4
    assert report.verifiable_runs == 2
    assert report.unverifiable_runs == 2
    assert report.comparable_pairs == 1
    assert report.agreed_pairs == 1
    assert report.matched_agreement_rate == 1.0
    assert report.excluded["unverifiable-legacy-case"] == 1
    assert report.excluded["empty-scenarios"] == 1
    assert report.matched_accuracy_by_runner[CLAUDE].scored == 1
    assert report.matched_accuracy_by_runner[CURSOR].scored == 1
    assert report.pairs[0].truth_result == "PASS"


def test_matched_equivalence_canonical_types_invalid_rules_and_conflicting_truth():
    from lib.qa_provider_eval import (
        GradingRules,
        candidate_from_rows,
        compare_matched_pairs,
        scenario_bundle_hash,
        verify_matched_pair,
    )

    int_target = _case("qa-1", target={"flag": 1})
    bool_target = _case("qa-1", target={"flag": True})
    assert int_target != bool_target
    assert scenario_bundle_hash((int_target,)) != scenario_bundle_hash((bool_target,))

    with pytest.raises(ValueError):
        GradingRules(scope="none")
    with pytest.raises(ValueError):
        GradingRules(scope="targeted", regression=("qa-1",), new=("qa-1",))

    unknown_reg_primary = _candidate(
        ticket_id="301", runner=CLAUDE, arm="primary",
        cases=(_case("qa-1"),), grading_rules=_rules(regression=("qa-99",)),
    )
    unknown_reg_shootout = _candidate(
        ticket_id="301", runner=CURSOR, arm="shootout",
        cases=(_case("qa-1"),), grading_rules=_rules(regression=("qa-99",)),
    )
    assert verify_matched_pair(unknown_reg_primary, unknown_reg_shootout).reason == "missing-grading-rules"

    bad_live_job = job("j-bad", 60, detail={
        "scope": "targeted", "runner": CLAUDE, "arm": "primary",
        "scenarios": ["qa-1"],
        "live": [{"id": "qa-1", "criterion": "ac-1", "steps": "Visit /", "passes": "", "saves": []}],
        "regression": [], "new": [],
    })
    bad_live_run = run("j-bad", repo="private/repo", ticket_id="t-bad", arm="primary", attempt=1, runner=CLAUDE)
    bad_candidate = candidate_from_rows(bad_live_job, bad_live_run)

    conflict_primary = _candidate(
        ticket_id="302", runner=CLAUDE, arm="primary", result="PASS",
        cases=(_case("qa-1"),), grading_rules=_rules(), truth_result="PASS",
    )
    conflict_shootout = _candidate(
        ticket_id="302", runner=CURSOR, arm="shootout", result="PASS",
        cases=(_case("qa-1"),), grading_rules=_rules(), truth_result="FAIL",
    )

    report = compare_matched_pairs([bad_candidate, conflict_primary, conflict_shootout])
    assert report.coverage_runs == 3
    assert report.unverifiable_runs == 1
    assert report.excluded["unverifiable-legacy-case"] == 1
    assert report.comparable_pairs == 1
    assert report.pairs[0].truth_result is None
    assert report.matched_accuracy_by_runner == {}


def _live_row(qa_id="qa-1"):
    return {
        "id": qa_id,
        "criterion": "ac-1",
        "steps": "Visit /",
        "passes": "Title is Home",
        "pack": "p1",
        "saves": [],
    }


def _row_pair(*, p_detail_extra=None, s_detail_extra=None, p_run_extra=None, s_run_extra=None,
              p_job_extra=None, s_job_extra=None, p_scope="targeted", s_scope="targeted"):
    live = [_live_row("qa-1")]
    p_detail = {
        "scope": p_scope, "runner": CLAUDE, "arm": "primary",
        "scenarios": ["qa-1"], "live": live, "regression": [], "new": [],
        **(p_detail_extra or {}),
    }
    s_detail = {
        "scope": s_scope, "runner": CURSOR, "arm": "shootout",
        "scenarios": ["qa-1"], "live": live, "regression": [], "new": [],
        **(s_detail_extra or {}),
    }
    p_job = job("j-p", 50, **{
        "head": "a" * 40, "ticket_id": "t-1", "attempt": 1, "detail": p_detail, **(p_job_extra or {}),
    })
    s_job = job("j-s", 51, **{
        "head": "a" * 40, "ticket_id": "t-1", "attempt": 1, "detail": s_detail, **(s_job_extra or {}),
    })
    p_run = run("j-p", **{
        "repo": "private/repo", "ticket_id": "t-1", "head": "a" * 40, "scope": p_scope,
        "runner": CLAUDE, "arm": "primary", "round": 1, "attempt": 1, "result": "PASS", **(p_run_extra or {}),
    })
    s_run = run("j-s", **{
        "repo": "private/repo", "ticket_id": "t-1", "head": "a" * 40, "scope": s_scope,
        "runner": CURSOR, "arm": "shootout", "round": 1, "attempt": 1, "result": "PASS", **(s_run_extra or {}),
    })
    return (p_job, p_run), (s_job, s_run)


def test_candidate_from_rows_rejects_contradictory_explicit_grading_rules_scope():
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs, verify_matched_pair

    explicit = {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True}
    (p_job, p_run), (s_job, s_run) = _row_pair(
        p_scope="targeted", s_scope="full",
        p_detail_extra={"grading_rules": explicit},
        s_detail_extra={"grading_rules": explicit},
    )
    primary = candidate_from_rows(p_job, p_run, truth_result="PASS")
    shootout = candidate_from_rows(s_job, s_run, truth_result="PASS")

    verification = verify_matched_pair(primary, shootout)
    assert not verification.matched
    assert verification.reason == "missing-grading-rules"
    assert verification.primary_verifiable and not verification.shootout_verifiable

    report = compare_matched_pairs([primary, shootout])
    assert report.coverage_runs == 2
    assert report.verifiable_runs == 1
    assert report.unverifiable_runs == 1
    assert report.comparable_pairs == 0
    assert report.matched_accuracy_by_runner == {}
    assert report.excluded["missing-grading-rules"] == 2

    (ok_p_job, ok_p_run), (ok_s_job, ok_s_run) = _row_pair(
        p_scope="targeted", s_scope="targeted",
        p_detail_extra={"grading_rules": explicit},
        s_detail_extra={"grading_rules": explicit},
    )
    ok_report = compare_matched_pairs([
        candidate_from_rows(ok_p_job, ok_p_run, truth_result="PASS"),
        candidate_from_rows(ok_s_job, ok_s_run, truth_result="PASS"),
    ])
    assert ok_report.comparable_pairs == 1
    assert ok_report.matched_accuracy_by_runner[CLAUDE].scored == 1
    assert ok_report.matched_accuracy_by_runner[CURSOR].scored == 1


@pytest.mark.parametrize(
    ("s_detail_extra", "s_run_extra", "s_job_extra"),
    [
        (
            {"grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True}},
            {"scope": "full"},
            None,
        ),
        (
            {
                "scope": "full",
                "grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True},
            },
            {"scope": None},
            None,
        ),
        (
            {"grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True}},
            None,
            {"scope": "full"},
        ),
        (
            {
                "scope": "",
                "grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True},
            },
            None,
            None,
        ),
        (
            {"scope": ""},
            None,
            None,
        ),
        (
            {
                "regression": ["qa-1"],
                "grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True},
            },
            None,
            None,
        ),
        (
            {
                "new": ["qa-1"],
                "grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True},
            },
            None,
            None,
        ),
        (
            {
                "require_clean_audit": False,
                "grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True},
            },
            None,
            None,
        ),
        (
            {
                "exploration": {"minutes": 1, "actions": 2},
                "grading_rules": {"scope": "targeted", "regression": [], "new": [], "require_clean_audit": True},
            },
            None,
            None,
        ),
        (
            {
                "exploration_policy": None,
                "exploration": {"minutes": 1, "actions": 2},
            },
            None,
            None,
        ),
        (
            {
                "grading_rules": {
                    "scope": "targeted", "regression": [], "new": [], "require_clean_audit": True,
                    "exploration_policy": {"flag": 1}, "exploration": {"flag": True},
                },
            },
            None,
            None,
        ),
    ],
)
def test_candidate_from_rows_rejects_contradictory_grading_evidence_paths(s_detail_extra, s_run_extra, s_job_extra):
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs

    (p_job, p_run), (s_job, s_run) = _row_pair(
        s_detail_extra=s_detail_extra,
        s_run_extra=s_run_extra,
        s_job_extra=s_job_extra,
    )
    report = compare_matched_pairs([
        candidate_from_rows(p_job, p_run, truth_result="PASS"),
        candidate_from_rows(s_job, s_run, truth_result="PASS"),
    ])
    assert report.coverage_runs == 2
    assert report.verifiable_runs == 1
    assert report.unverifiable_runs == 1
    assert report.comparable_pairs == 0
    assert report.matched_accuracy_by_runner == {}
    assert report.excluded["missing-grading-rules"] == 2


def test_candidate_from_rows_excludes_spilled_exploration_after_spill_cold(tmp_path):
    from lib import job_detail
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs

    db_path = tmp_path / "orch.db"
    make_db(db_path)
    p_detail = {
        "scope": "targeted", "runner": CLAUDE, "arm": "primary",
        "scenarios": ["qa-1"], "live": [_live_row("qa-1")], "regression": [], "new": [],
        "exploration": {"minutes": 1, "actions": 2, "scenarios": ["qa-1"], "reset": "x" * 1100},
    }
    s_detail = {
        "scope": "targeted", "runner": CURSOR, "arm": "shootout",
        "scenarios": ["qa-1"], "live": [_live_row("qa-1")], "regression": [], "new": [],
    }
    p_run = run("j-p", repo="private/repo", ticket_id="t-cold", head="a" * 40, scope="targeted",
                runner=CLAUDE, arm="primary", round=1, attempt=1, result="PASS")
    s_run = run("j-s", repo="private/repo", ticket_id="t-cold", head="a" * 40, scope="targeted",
                runner=CURSOR, arm="shootout", round=1, attempt=1, result="PASS")
    s_job = job("j-s", 51, head="a" * 40, ticket_id="t-cold", attempt=1, detail=s_detail)

    before_job = job("j-p", 50, head="a" * 40, ticket_id="t-cold", attempt=1, detail=p_detail)
    before = compare_matched_pairs([
        candidate_from_rows(before_job, p_run, truth_result="PASS"),
        candidate_from_rows(s_job, s_run, truth_result="PASS"),
    ])
    assert before.comparable_pairs == 0
    assert before.matched_accuracy_by_runner == {}
    assert before.excluded["mismatched-grading-rules"] == 2

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)",
            ("private/repo", "t-cold", "merged"),
        )
        conn.execute(
            """INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
               timeout_seconds, generation, attempt, head, detail, state, created_at, last_activity_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("j-p", "d-jp", "private/repo", "t-cold", "qa", "qa", "c1", 900, 1, 1, "a" * 40,
             json.dumps(p_detail), "done", 10.0, 20.0, 20.0),
        )
        conn.commit()
        assert job_detail.spill_cold(conn) == 1
        stored_detail = conn.execute("SELECT detail FROM jobs WHERE id = 'j-p'").fetchone()[0]
        restored_detail = job_detail.load_row(conn, "j-p", stored_detail)

    assert json.loads(stored_detail)["spilled"] == ["exploration"]

    stored_job = job("j-p", 50, head="a" * 40, ticket_id="t-cold", attempt=1, detail=stored_detail)
    stored_report = compare_matched_pairs([
        candidate_from_rows(stored_job, p_run, truth_result="PASS"),
        candidate_from_rows(s_job, s_run, truth_result="PASS"),
    ])
    assert stored_report.coverage_runs == 2
    assert stored_report.verifiable_runs == 1
    assert stored_report.unverifiable_runs == 1
    assert stored_report.comparable_pairs == 0
    assert stored_report.matched_accuracy_by_runner == {}
    assert stored_report.excluded["missing-grading-rules"] == 2

    restored_job = job("j-p", 50, head="a" * 40, ticket_id="t-cold", attempt=1, detail=restored_detail)
    restored_report = compare_matched_pairs([
        candidate_from_rows(restored_job, p_run, truth_result="PASS"),
        candidate_from_rows(s_job, s_run, truth_result="PASS"),
    ])
    assert restored_report.coverage_runs == 2
    assert restored_report.verifiable_runs == 2
    assert restored_report.comparable_pairs == 0
    assert restored_report.matched_accuracy_by_runner == {}
    assert restored_report.excluded["mismatched-grading-rules"] == 2


@pytest.mark.parametrize(
    ("spilled_value", "expected_reason"),
    [
        (["grading_rules"], "missing-grading-rules"),
        (["scope"], "missing-grading-rules"),
        (["regression"], "missing-grading-rules"),
        (["new"], "missing-grading-rules"),
        (["require_clean_audit"], "missing-grading-rules"),
        (["exploration_policy"], "missing-grading-rules"),
        (["scenarios"], "unverifiable-legacy-case"),
        (["live"], "unverifiable-legacy-case"),
        ("exploration", "unverifiable-legacy-case"),
        ([123], "unverifiable-legacy-case"),
        (True, "unverifiable-legacy-case"),
        (None, "unverifiable-legacy-case"),
    ],
)
def test_candidate_from_rows_treats_spilled_proof_or_malformed_marker_as_unverifiable(spilled_value, expected_reason):
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs

    (p_job, p_run), (s_job, s_run) = _row_pair(
        p_detail_extra={"spilled": spilled_value},
    )
    report = compare_matched_pairs([
        candidate_from_rows(p_job, p_run, truth_result="PASS"),
        candidate_from_rows(s_job, s_run, truth_result="PASS"),
    ])
    assert report.coverage_runs == 2
    assert report.verifiable_runs == 1
    assert report.unverifiable_runs == 1
    assert report.comparable_pairs == 0
    assert report.matched_accuracy_by_runner == {}
    assert report.excluded[expected_reason] == 2


def test_candidate_from_rows_spilled_base_commit_vs_unrelated_spilled_keys():
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs

    (p_job, p_run), (s_job, s_run) = _row_pair(
        p_detail_extra={"spilled": ["base_commit"]},
    )
    base_report = compare_matched_pairs([
        candidate_from_rows(p_job, p_run, truth_result="PASS"),
        candidate_from_rows(s_job, s_run, truth_result="PASS"),
    ])
    assert base_report.coverage_runs == 2
    assert base_report.comparable_pairs == 0
    assert base_report.matched_accuracy_by_runner == {}
    assert base_report.excluded["insufficient-identity"] == 1
    assert base_report.excluded["missing-counterpart"] == 1

    (ok_p_job, ok_p_run), (ok_s_job, ok_s_run) = _row_pair(
        p_detail_extra={"spilled": ["brief_text", "evidence", "knowledge"]},
    )
    ok_report = compare_matched_pairs([
        candidate_from_rows(ok_p_job, ok_p_run, truth_result="PASS"),
        candidate_from_rows(ok_s_job, ok_s_run, truth_result="PASS"),
    ])
    assert ok_report.coverage_runs == 2
    assert ok_report.verifiable_runs == 2
    assert ok_report.comparable_pairs == 1
    assert ok_report.matched_accuracy_by_runner[CLAUDE].scored == 1
    assert ok_report.matched_accuracy_by_runner[CURSOR].scored == 1


def _assessment(name, *, pr=101, runner=CLAUDE, result="PASS", actual="PASS", passes="Banner shows Saved",
                scope="targeted", environment="mac", attempt=1, created=20, cost=1):
    from lib.eval_qa_attribution import ClassifiedRun
    from lib.qa_attribution import Attribution
    from lib.qa_audit import RunIdentity
    from lib.qa_provider_eval import ScenarioTruth

    case = _case(passes=passes)
    identity = RunIdentity("org/app", "run-" + name, "a" * 40, "b" * 40, "a" * 40)
    detail = {
        "runner": runner, "pr_number": pr, "scope": scope, "base_commit": identity.base_commit,
        "scenarios": [case.id], "live": [case.canonical_payload()], "new": [], "regression": [],
        "assignment": {"selected": {"runner": runner, "environment": environment}, "policy_version": "v1"},
    }
    assignment = job(name, created, repo=identity.repo, head=identity.head, ticket_id=str(pr),
                     detail=detail, attempt=attempt)
    report = run(name, scope=scope, runner=runner, attempt=attempt, head=identity.head, result=result)
    physical = lane(name, name, runner=runner, agent_id="private")
    prediction = "verified" if result == "PASS" else Attribution("product-defect", "builder", "private trace")
    evidence = ClassifiedRun(identity, runner, result, {case.id: prediction}, "clean")
    truth = ScenarioTruth(identity, case.id, case.fingerprint(), actual, "operator", 99, in_assigned_scope=True)
    usage = dict(job_id=name, cost_usd=cost, tokens_unknown=0, cost_estimated=0, finished_at=98, updated_at=98)
    return dict(jobs=[assignment], qa_runs=[report], qa_lanes=[physical], job_telemetry=[usage],
                evidence=[evidence], truth=[truth])


def _report_inputs(tmp_path, samples):
    rows = {key: [row for sample in samples for row in sample[key]] for key in samples[0]}
    truth, evidence = rows.pop("truth"), rows.pop("evidence")
    return dict(fixture=fixture(tmp_path, **rows), until=datetime.fromisoformat(UNTIL),
                limit=100, evidence=evidence, truth=truth)


def _score(tmp_path, *samples, effect=0.1):
    from lib.qa_provider_eval import provider_report

    return provider_report(**_report_inputs(tmp_path, samples), min_useful_effect=effect)


@pytest.mark.parametrize("pr,original,failure", [
    (5925, "Retained mobile archive opens", "Pruned mobile archive is unavailable"),
    (5912, "Targeted journey succeeds", "Fallback journey succeeds"),
])
def test_scope_control_same_review_failure_only_counts_inside_assigned_pass_test(tmp_path, pr, original, failure):
    omitted = _assessment("review", pr=pr, passes=original)
    included = _assessment("review", pr=pr, passes=failure, actual="FAIL")
    omitted["truth"].append(replace(included["truth"][0], in_assigned_scope=False))
    before = _score(tmp_path, omitted).providers[CLAUDE]
    assert before.outcomes == {"true_pass": 1, "coverage_gap": 1}
    assert before.accuracy.rate == 1
    after = _score(tmp_path, included).providers[CLAUDE]
    assert after.outcomes == {"miss": 1}
    assert after.accuracy.rate == 0
    included["truth"].clear()
    assert _score(tmp_path, included).providers[CLAUDE].outcomes == {"unscored": 1}


def test_metrics_first_assignment_return_proof_time_lost_retries_and_measured_cost(tmp_path):
    from lib.qa_audit import AskedScenario, audit

    first = _assessment("first", created=7, cost=2)
    defect = _assessment("defect", result="FAIL", actual="FAIL", created=67, cost=3)
    alarm = _assessment("alarm", result="FAIL", cost=7)
    alarm["job_telemetry"][0]["tokens_unknown"] = 1
    dirty = _assessment("dirty", cost=5)
    gaps = audit([], [AskedScenario("qa-1", "after", "output")], start_commit="a", current_head="a")
    dirty["evidence"][0] = replace(dirty["evidence"][0], audit=gaps)
    timeout = _assessment("timeout", cost=4, pr=102)
    timeout["qa_runs"][0]["result"] = "BLOCKED"
    timeout["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time")
    timeout["qa_lanes"].append(lane("timeout", "second", attempt=2, state="gap", reason="handover-ended",
                                    started_at=91, finished_at=97, agent_id="private"))
    retry = _assessment("retry", attempt=2, cost=6, pr=102, created=60)
    report = _score(tmp_path, first, defect, alarm, dirty, timeout, retry)
    score = report.providers[CLAUDE]
    assert (score.first_return.successes, score.first_return.total) == (4, 5)
    assert (score.evidence_valid.successes, score.evidence_valid.total) == (3, 4)
    assert score.outcomes == {"true_pass": 1, "true_fail": 1, "false_alarm": 1, "unproven": 1}
    assert score.accuracy.rate == 2 / 4
    assert score.no_result_minutes == 9 / 60
    assert score.missing_handover_minutes == 6 / 60
    assert (score.assignment_retries, score.lane_retries) == (1, 1)
    assert score.timed_verdicts == 3
    assert score.p50_seconds == 77
    assert score.p90_seconds == pytest.approx(87.4)
    assert (score.measured_jobs, score.measured_cost_usd, score.measured_correct_jobs) == (5, 20, 2)
    assert score.cost_per_correct_usd == 10
    assert report.excluded == {"retry": 1, "blocked": 1, "unproven": 1, "unmeasured-cost": 1}
    assert "private" not in repr(report)


def test_metrics_unknown_conflicting_late_and_self_rulings_cannot_supply_truth(tmp_path):
    for change in (dict(judged_by=" CLAUDE-CLOUD "), dict(judged_by=" "), dict(judged_at=101),
                   dict(result="REVISE"), dict(in_assigned_scope=None), dict(case_hash=None)):
        sample = _assessment("unknown")
        sample["truth"] = [replace(sample["truth"][0], **change)]
        score = _score(tmp_path, sample).providers[CLAUDE]
        assert score.accuracy.rate is None and score.outcomes == {"unscored": 1}
        assert score.cost_per_correct_usd is None
    conflict = _assessment("conflict")
    conflict["truth"].append(replace(conflict["truth"][0], result="FAIL"))
    assert _score(tmp_path, conflict).excluded == {"unscored": 1}


def test_metrics_frozen_dispositions_and_missing_proof(tmp_path):
    late = _assessment("late")
    late["qa_runs"][0]["finished_at"] = 101
    cancelled = _assessment("cancelled")
    cancelled["qa_runs"][0].update(state="cancelled", result=None)
    absent = _assessment("absent")
    absent["evidence"].clear()
    absent["job_telemetry"][0]["updated_at"] = 101
    never = _assessment("never")
    never["qa_lanes"].clear()
    never["qa_runs"].clear()
    report = _score(tmp_path, late, cancelled, absent, never)
    score = report.providers[CLAUDE]
    assert (score.first_return.successes, score.first_return.total) == (1, 1)
    assert score.evidence_valid.rate == 0 and score.p50_seconds is score.p90_seconds is None
    assert score.measured_jobs == 0 and score.outcomes == {"unproven": 1}
    assert report.excluded == {"open": 1, "cancelled": 1, "never-launched": 1, "unproven": 1, "unmeasured-cost": 1}


def test_stratification_by_immutable_journey_scope_environment_and_model(tmp_path):
    baseline = _assessment("base")
    model = _assessment("model")
    model["jobs"][0]["detail"]["assignment"]["selected"]["model"] = "private-model"
    report = _score(tmp_path, baseline, model, _assessment("other", passes="Fallback succeeds"),
                    _assessment("smoke", scope="smoke"), _assessment("linux", environment="linux"))
    assert len(report.strata) == 5
    assert {s.scope for s in report.strata} == {"smoke", "targeted"}
    assert len({s.journey for s in report.strata}) == 2
    assert len({s.environment_version for s in report.strata}) == 3
    assert all(s.providers[CLAUDE].accuracy.total == 1 for s in report.strata)
    assert "private-model" not in repr(report)


def test_cluster_kish_taylor_and_wilson_floor(tmp_path):
    samples = [_assessment(str(i), pr=101 if i < 3 else 102, actual="FAIL" if i < 3 else "PASS") for i in range(4)]
    score = _score(tmp_path, *samples).providers[CLAUDE]
    accuracy = score.accuracy
    assert (accuracy.rate, accuracy.n_clusters, accuracy.effective_clusters) == (0.25, 2, 1.6)
    assert accuracy.standard_error == pytest.approx(0.375)
    assert accuracy.low == 0 and accuracy.high == pytest.approx(0.985)
    assert score.first_return.low == pytest.approx(1.6 / (1.6 + 1.96**2))
    single = _score(tmp_path, *samples[:3]).providers[CLAUDE].accuracy
    assert single.standard_error is None and single.low == 0 and single.high > 0.79


def test_mde_checks_effect_against_uncertainty_without_selecting_a_provider(tmp_path):
    samples = [_assessment(f"{provider}-{i}", pr=i, runner=provider, actual=actual)
               for provider, actual in ((CLAUDE, "PASS"), (CURSOR, "FAIL")) for i in range(20)]
    small = _score(tmp_path, samples[0], samples[-1]).effects[0]
    assert small.metric == "accuracy" and small.delta == 1 and not small.clears_minimum
    report = _score(tmp_path, *samples, effect=0.5)
    accuracy, reliability, validity, verified = report.effects
    assert (accuracy.left, accuracy.right, accuracy.delta) == (CLAUDE, CURSOR, 1)
    assert accuracy.low > report.min_useful_effect and accuracy.clears_minimum
    assert not reliability.clears_minimum and not validity.clears_minimum
    assert not _score(tmp_path, *samples, effect=0.95).effects[0].clears_minimum
    with pytest.raises(ValueError):
        _score(tmp_path, *samples, effect=float("nan"))


def test_metrics_split_journeys_without_duplicating_job_cost_or_inheriting_run_verdict(tmp_path):
    sample = _assessment("mixed", result="FAIL", actual="FAIL", cost=5)
    other = _case("qa-2", passes="Fallback succeeds")
    detail = sample["jobs"][0]["detail"]
    detail["scenarios"].append(other.id)
    detail["live"].append(other.canonical_payload())
    sample["evidence"][0].scenarios[other.id] = "verified"
    sample["truth"].append(replace(sample["truth"][0], scenario_id=other.id, case_hash=other.fingerprint()))
    report = _score(tmp_path, sample)
    score = report.providers[CLAUDE]
    assert (score.first_return.total, score.measured_jobs, score.cost_per_correct_usd) == (1, 1, None)
    assert score.outcomes == {"true_fail": 1, "miss": 1}
    assert len({s.journey for s in report.strata}) == 2
    assert sorted(s.providers[CLAUDE].accuracy.rate for s in report.strata) == [0, 1]


def test_metrics_require_consistent_run_and_revision_for_independent_truth(tmp_path):
    for key, value in (("head", "c" * 40), ("run_id", "another-run")):
        sample = _assessment("wrong")
        sample["jobs"][0]["detail"][key] = value
        report = _score(tmp_path, sample)
        assert report.providers[CLAUDE].first_return.total == 1
        assert report.providers[CLAUDE].accuracy.total == 0
        assert report.excluded == {"insufficient-identity": 1}


def test_metrics_keep_assigned_cohort_and_reject_fallback_self_grading(tmp_path):
    sample = _assessment("fallback")
    sample["jobs"][0]["detail"]["assignment"]["selected"]["runner"] = CURSOR
    sample["truth"][0] = replace(sample["truth"][0], judged_by=CLAUDE)
    sample["job_telemetry"][0]["cost_estimated"] = 1
    report = _score(tmp_path, sample)
    assert set(report.providers) == {CURSOR}
    assert report.providers[CURSOR].evidence_valid.rate == 1
    assert report.providers[CURSOR].measured_jobs == 0
    assert report.providers[CURSOR].outcomes == {"unscored": 1}


def _insert_assessment(db, sample):
    assignment = sample["jobs"][0]
    rows = {
        "jobs": dict(assignment, dedupe_key="qa-" + assignment["id"], recipient="qa", source_comment_id="private",
                     timeout_seconds=900, generation=1, last_activity_at=98),
        "qa_runs": dict({"arm": "primary"}, **sample["qa_runs"][0], repo=assignment["repo"],
                        ticket_id=assignment["ticket_id"]),
    }
    lanes = [dict(physical, run_id=sample["qa_runs"][0]["run_id"], lane_no=number, scenarios='["qa-1"]',
                  commit_sha=assignment["head"], base_commit="b" * 40)
             for number, physical in enumerate(sample["qa_lanes"], 1)]
    for table, row in [*rows.items(), *(("qa_lanes", physical) for physical in lanes)]:
        values = [json.dumps(v) if isinstance(v, dict) else v for v in row.values()]
        db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", values)
    db.commit()


def test_metrics_sqlite_and_fixture_use_same_frozen_measurements(tmp_path):
    from lib.qa_provider_eval import provider_report
    from tests.dashboard_test_support import add_telemetry

    sample = _assessment("job", cost=2.5)
    expected = _score(tmp_path, sample)
    path = tmp_path / "frozen.db"
    make_db(path)
    with closing(sqlite3.connect(path)) as db:
        _insert_assessment(db, sample)
    add_telemetry(path, **sample["job_telemetry"][0])
    before = path.read_bytes()
    report = provider_report(db=path, until=datetime.fromisoformat(UNTIL), limit=100, min_useful_effect=0.1,
                             evidence=sample["evidence"], truth=sample["truth"])
    assert report == expected and report.providers[CLAUDE].cost_per_correct_usd == 2.5
    assert path.read_bytes() == before


LATE = "1970-01-01T00:16:40Z"


def _clocked(name, *, settled, runner=CLAUDE, result="PASS", pr=101):
    sample = _assessment(name, runner=runner, result=result, actual=result, created=5, pr=pr)
    sample["jobs"][0]["finished_at"] = 743
    sample["qa_runs"][0].update(started_at=5, finished_at=settled)
    sample["qa_lanes"][0].update(launch_called_at=12, started_at=20, finished_at=740)
    return sample


def _clock_report(tmp_path, *samples, until=LATE):
    from lib.qa_provider_eval import provider_report

    inputs = _report_inputs(tmp_path, samples) | {"until": datetime.fromisoformat(until)}
    return provider_report(**inputs, min_useful_effect=0.1)


def _clocks(report):
    assert sum(m.timed_verdicts for m in report.providers.values()) == sum(
        m.accepted_lane_verdicts for m in report.providers.values()
    ) + sum(report.accepted_lane_excluded.values())
    return {provider: (m.timed_verdicts, m.p50_seconds, m.p90_seconds, m.accepted_lane_verdicts,
                       m.accepted_lane_p50_seconds, m.accepted_lane_p90_seconds)
            for provider, m in report.providers.items()}


def test_lane_clock_holds_while_swapping_only_settlement_swaps_turnaround(tmp_path):
    from lib.qa_provider_eval import compare_unpaired

    def report(claude, cursor):
        return _clock_report(tmp_path, _clocked("a", settled=claude),
                             _clocked("b", runner=CURSOR, settled=cursor, pr=102))

    before, after = report(789, 950), report(950, 789)
    assert _clocks(before) == {CLAUDE: (1, 784, 784, 1, 720, 720), CURSOR: (1, 945, 945, 1, 720, 720)}
    assert _clocks(after) == {CLAUDE: (1, 945, 945, 1, 720, 720), CURSOR: (1, 784, 784, 1, 720, 720)}
    assert before.accepted_lane_excluded == after.accepted_lane_excluded == {}
    clock_fields = ("p50_seconds", "p90_seconds")
    for provider in (CLAUDE, CURSOR):
        assert replace(before.providers[provider], **dict.fromkeys(clock_fields)) == replace(
            after.providers[provider], **dict.fromkeys(clock_fields))
    assert compare_unpaired(before, CLAUDE, CURSOR) == compare_unpaired(after, CLAUDE, CURSOR)


def _base_lane(sample):
    sample["qa_lanes"].append(lane(sample["jobs"][0]["id"], "base", kind="base-check", slice=2, launch_called_at=741,
                                   started_at=742, finished_at=760, agent_id="private"))


def _lane_retry(sample):
    sample["qa_lanes"][0].update(state="gap", reason="handover-ended", finished_at=30)
    sample["qa_lanes"].append(lane("c", "retry", attempt=2, launch_called_at=31, started_at=32, finished_at=740,
                                   agent_id="private"))


def _second_head(sample):
    sample["qa_lanes"].append(lane("c", "slice-2", slice=2, launch_called_at=12, started_at=20, finished_at=700,
                                   agent_id="private"))


def _fallback(sample):
    sample["jobs"][0]["detail"]["assignment"]["selected"]["runner"] = CURSOR


def _unaccepted(sample):
    sample["qa_lanes"][0].pop("agent_id")


def _late_acceptance(sample):
    sample["qa_lanes"][0]["launch_called_at"] = 30


TURNAROUND_ONLY = (1, 784, 784, 0, None, None)
NEITHER = (0, None, None, 0, None, None)


@pytest.mark.parametrize("change,until,clocks,lane_excluded,excluded", [
    (None, LATE, {CLAUDE: (1, 784, 784, 1, 720, 720)}, {}, {}),
    ("fail-with-base", LATE, {CLAUDE: (1, 784, 784, 1, 720, 720)}, {}, {}),
    ("assignment-retry", LATE, {CLAUDE: NEITHER}, {}, {"retry": 1}),
    (_lane_retry, LATE, {CLAUDE: TURNAROUND_ONLY}, {"lane-retry": 1}, {"lane-retry": 1}),
    (_second_head, LATE, {CLAUDE: TURNAROUND_ONLY}, {"multiple-head-lanes": 1}, {}),
    (_fallback, LATE, {CURSOR: TURNAROUND_ONLY}, {"fallback": 1}, {}),
    ("shootout", LATE, {CLAUDE: TURNAROUND_ONLY}, {"shootout": 1}, {}),
    (_unaccepted, LATE, {CLAUDE: NEITHER}, {}, {"unproven": 1}),
    (_late_acceptance, LATE, {CLAUDE: NEITHER}, {}, {"unproven": 1}),
    ("lane-after-cutoff", "1970-01-01T00:15:00Z", {CLAUDE: TURNAROUND_ONLY}, {"lane-open": 1}, {}),
    (None, "1970-01-01T00:13:00Z", {}, {}, {"open": 1}),
])
def test_lane_clock_denominator_edges(tmp_path, change, until, clocks, lane_excluded, excluded):
    sample = _clocked("c", settled=789, result="FAIL" if change == "fail-with-base" else "PASS")
    if change == "fail-with-base":
        _base_lane(sample)
    elif change == "assignment-retry":
        sample["jobs"][0]["attempt"] = sample["qa_runs"][0]["attempt"] = 2
    elif change == "shootout":
        sample["qa_runs"][0]["arm"] = "shootout"
    elif change == "lane-after-cutoff":
        sample["qa_lanes"][0]["finished_at"] = 950
    elif change is not None:
        change(sample)
    report = _clock_report(tmp_path, sample, until=until)
    assert _clocks(report) == clocks
    assert report.accepted_lane_excluded == lane_excluded
    assert report.excluded == excluded


def test_lane_clock_sqlite_and_fixture_render_the_same_redacted_report(tmp_path):
    from lib.qa_provider_eval import provider_report, render
    from tests.dashboard_test_support import add_telemetry

    samples = [_clocked("pass", settled=789), _clocked("fail", settled=950, runner=CURSOR, result="FAIL", pr=102),
               _clocked("both", settled=800, pr=103)]
    _base_lane(samples[1])
    _second_head(samples[2])
    samples[2]["qa_lanes"][1]["job_id"] = "both"
    expected = render(_clock_report(tmp_path, *samples))
    path = tmp_path / "frozen.db"
    make_db(path)
    with closing(sqlite3.connect(path)) as db:
        for sample in samples:
            _insert_assessment(db, sample)
    for sample in samples:
        add_telemetry(path, **sample["job_telemetry"][0])
    report = provider_report(db=path, until=datetime.fromisoformat(LATE), limit=100, min_useful_effect=0.1,
                             evidence=[e for s in samples for e in s["evidence"]],
                             truth=[t for s in samples for t in s["truth"]])
    assert render(report) == expected == redact(expected)
    rendered = json.loads(expected)
    assert rendered["accepted_lane_excluded"] == {"multiple-head-lanes": 1}
    assert {provider: (m["timed_verdicts"], m["accepted_lane_verdicts"],
                       m["accepted_lane_p50_seconds"]) for provider, m in rendered["providers"].items()} == {
        CLAUDE: (2, 1, 720), CURSOR: (1, 1, 720)}
    assert "private" not in expected


def test_metrics_render_deterministic_aggregate_without_source_content(tmp_path):
    from lib.qa_provider_eval import render

    first = _assessment("private-run", passes="Visit https://private.example", environment="private-host")
    second = _assessment("other", runner=CURSOR, result="FAIL")
    text = render(_score(tmp_path, first, second))
    assert text == render(_score(tmp_path, second, first)) == redact(text)
    assert "private" not in text and "https" not in text and "operator" not in text
    rendered = json.loads(text)
    assert rendered["providers"][CLAUDE]["accuracy"]["successes"] == 1
    assert (rendered["until"], rendered["limit"]) == (UNTIL, 100)


def test_metrics_unreported_launch_counts_but_ambiguous_attempt_and_launch_stay_separate(tmp_path):
    timeout = _assessment("no-result")
    timeout["qa_runs"].clear()
    timeout["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=80)
    unknown = _assessment("unknown")
    unknown["qa_lanes"][0].pop("agent_id")
    retry = _assessment("retry", attempt=2)
    retry["qa_runs"][0]["attempt"] = 1
    report = _score(tmp_path, timeout, unknown, retry)
    score = report.providers[CLAUDE]
    assert (score.first_return.successes, score.first_return.total) == (0, 1)
    assert score.no_result_minutes == 9 / 60 and score.accuracy.rate is None
    assert report.excluded == {"unreported": 1, "unknown-launch": 1, "conflicting-attempt": 1}


def _pairs(n, *, claude="PASS", cursor="PASS", truth="PASS", attempt=1, swap=False, start=0, **fields):
    rules, cases = _rules(), (_case(),)
    runners = ((CLAUDE, claude), (CURSOR, cursor))
    candidates = []
    for i in range(start, start + n):
        arms = runners[::-1] if swap and i % 2 else runners
        for arm, (runner, result) in zip(("primary", "shootout"), arms):
            candidates.append(_candidate(ticket_id=str(i), runner=runner, arm=arm, result=result, attempt=attempt,
                                         cases=cases, grading_rules=rules, truth_result=truth,
                                         **fields))
    return candidates


def _paired(*groups, effect=0.1, left=CLAUDE, right=CURSOR):
    from lib.qa_provider_eval import compare_matched_pairs, compare_paired

    return compare_paired(compare_matched_pairs([c for group in groups for c in group]), left, right, effect)


def _unpaired(tmp_path, *samples, left=CLAUDE, right=CURSOR, effect=0.1):
    from lib.qa_provider_eval import compare_unpaired

    return compare_unpaired(_score(tmp_path, *samples, effect=effect), left, right)


def _randomized(seed=5979, *, prs=40, cursor_wrong=1.0):
    import random

    rng = random.Random(seed)
    samples = []
    for pr in range(prs):
        runner = rng.choice((CLAUDE, CURSOR))
        wrong = runner == CURSOR and rng.random() < cursor_wrong
        samples.append(_assessment(f"{runner}-{pr}", pr=pr, runner=runner, actual="FAIL" if wrong else "PASS"))
    return samples


def test_paired_positive_control_finds_accuracy_difference_and_mirrors_under_relabel():
    verdict = _paired(_pairs(40, cursor="FAIL", evidence_valid=True))
    assert (verdict.design, verdict.verdict, verdict.favors, verdict.reasons) == ("paired", "difference", CLAUDE, ())
    mirrored = _paired(_pairs(40, cursor="FAIL", evidence_valid=True), left=CURSOR, right=CLAUDE)
    assert (mirrored.verdict, mirrored.favors) == ("difference", CLAUDE)
    assert mirrored.effects[0].delta == -verdict.effects[0].delta
    equal = _paired(_pairs(20, evidence_valid=True), effect=0.2)
    assert (equal.verdict, equal.favors) == ("equivalent", None)


def test_paired_provider_swaps_between_arms_cannot_change_the_verdict():
    fixed = _paired(_pairs(40, cursor="FAIL", evidence_valid=True))
    swapped = _paired(_pairs(40, cursor="FAIL", swap=True, evidence_valid=True))
    assert swapped == fixed and fixed.favors == CLAUDE
    same_provider = [replace(c, runner=CLAUDE) for c in _pairs(40, cursor="FAIL")]
    assert _paired(same_provider).reasons == ("no-overlap",)


def test_paired_one_sided_traffic_and_two_blocked_arms_are_inconclusive():
    one_sided = [c for c in _pairs(20, cursor="FAIL") if c.runner == CLAUDE]
    assert (_paired(one_sided).verdict, _paired(one_sided).reasons) == ("inconclusive", ("no-overlap",))
    blocked = _pairs(40, claude="BLOCKED", cursor="BLOCKED", truth=None)
    decisive = _pairs(1, cursor="FAIL", start=40)
    verdict = _paired(blocked, decisive)
    assert (verdict.verdict, verdict.favors, verdict.reasons) == ("inconclusive", None, ("imprecise",))


def test_paired_later_retries_cannot_supply_a_win():
    blocked = _pairs(20, cursor="BLOCKED", truth=None)
    retried = _pairs(40, cursor="FAIL", attempt=2, evidence_valid=True)
    assert _paired(blocked, retried).reasons == ("no-overlap",)
    counted = [replace(c, attempt=1) for c in retried]
    assert _paired(counted).favors == CLAUDE


def test_paired_rulings_by_either_participant_cannot_supply_shared_truth():
    rows = _pairs(40, cursor="FAIL", truth=None, evidence_valid=True)
    for judge in (CLAUDE, CURSOR):
        ruled = [replace(c, ruling="wrong", ruled_by=judge) if c.runner == CURSOR else c for c in rows]
        assert _paired(ruled).reasons == ("no-overlap",)
    independent = [replace(c, ruling="wrong", ruled_by="operator") if c.runner == CURSOR else c for c in rows]
    assert _paired(independent).favors == CLAUDE


def test_paired_participant_ruling_keeps_the_independent_truth_it_travels_with():
    rows = _pairs(40, cursor="FAIL", truth=None, evidence_valid=True)
    conflicting = [
        replace(c, truth_result="FAIL", ruling="wrong", ruled_by=CURSOR) if c.runner == CLAUDE
        else replace(c, truth_result="PASS")
        for c in rows
    ]
    assert _paired(conflicting).reasons == ("no-overlap",)
    sole = [replace(c, truth_result="PASS", ruling="right", ruled_by=CLAUDE) if c.runner == CLAUDE else c for c in rows]
    assert _paired(sole).favors == CLAUDE


def test_paired_ambiguous_truth_and_pr_clustered_precision_are_inconclusive():
    unknown = _pairs(20, cursor="FAIL", truth=None)
    assert _paired(unknown).reasons == ("no-overlap",)
    conflicting = [replace(c, truth_result="FAIL" if c.runner == CURSOR else "PASS") for c in _pairs(20, cursor="FAIL")]
    assert _paired(conflicting).reasons == ("no-overlap",)
    clustered = [replace(c, ticket_id=str(int(c.ticket_id) % 2), round=int(c.ticket_id) + 1)
                 for c in _pairs(20, cursor="FAIL")]
    verdict = _paired(clustered)
    assert (verdict.verdict, verdict.reasons) == ("inconclusive", ("imprecise",))
    assert _paired(_pairs(3, cursor="FAIL")).reasons == ("imprecise",)


def test_unpaired_randomized_positive_control_and_equivalence(tmp_path):
    verdict = _unpaired(tmp_path, *_randomized(prs=90))
    assert (verdict.design, verdict.verdict, verdict.favors, verdict.reasons) == ("unpaired", "difference", CLAUDE, ())
    assert _unpaired(tmp_path, *_randomized(cursor_wrong=0), effect=0.25).verdict == "equivalent"


def test_unpaired_one_sided_traffic_and_ambiguous_truth_are_inconclusive(tmp_path):
    one_sided = [_assessment(str(pr), pr=pr) for pr in range(40)]
    assert _unpaired(tmp_path, *one_sided).reasons == ("no-overlap",)
    ambiguous = _randomized()
    for sample in ambiguous:
        sample["truth"].append(replace(sample["truth"][0], result="FAIL" if sample["truth"][0].result == "PASS"
                                       else "PASS"))
    assert _unpaired(tmp_path, *ambiguous).reasons == ("no-overlap",)


def test_unpaired_provider_swap_and_unrandomized_assignment_cannot_win(tmp_path):
    swapped = _randomized()
    selected = swapped[0]["jobs"][0]["detail"]["assignment"]["selected"]
    selected["runner"] = CURSOR if selected["runner"] == CLAUDE else CLAUDE
    verdict = _unpaired(tmp_path, *swapped)
    assert (verdict.verdict, verdict.favors, verdict.reasons) == ("inconclusive", None, ("provider-swap",))
    legacy = _randomized()
    for sample in legacy:
        del sample["jobs"][0]["detail"]["assignment"]
    verdict = _unpaired(tmp_path, *legacy)
    assert (verdict.verdict, verdict.reasons) == ("inconclusive", ("unrandomized",))


def test_unpaired_later_retries_cannot_supply_a_win(tmp_path):
    first = [_assessment(f"{runner}-{pr}", pr=pr, runner=runner, actual="FAIL" if pr // 2 % 2 else "PASS")
             for pr, runner in enumerate([CLAUDE, CURSOR] * 20)]
    retries = [_assessment(f"retry-{pr}", pr=pr, attempt=2, created=30) for pr in range(40, 120)]
    assert _unpaired(tmp_path, *first, *retries).verdict != "difference"
    for sample in retries:
        sample["jobs"][0]["attempt"] = sample["qa_runs"][0]["attempt"] = 1
    assert _unpaired(tmp_path, *first, *retries).favors == CLAUDE


def test_unpaired_lane_retries_cannot_supply_a_win(tmp_path):
    samples = _randomized()
    for sample in samples:
        first = sample["qa_lanes"][0]
        if first["runner"] == CLAUDE:
            first.update(state="dropped", reason="wrong-method")
            sample["qa_lanes"].append(dict(first, lane_id=first["lane_id"] + "-retry", attempt=2, state="reported", reason=None,
                                           started_at=91, finished_at=96))
    report = _score(tmp_path, *samples)
    claude = report.providers[CLAUDE]
    assert claude.lane_retries == claude.first_return.total > 0
    assert claude.accuracy.total == 0 and report.excluded["lane-retry"] == claude.lane_retries
    verdict = _unpaired(tmp_path, *samples)
    assert (verdict.verdict, verdict.favors, verdict.reasons) == ("inconclusive", None, ("no-overlap",))


def test_unpaired_uneven_scenario_difficulty_never_decides_from_pooled_rate(tmp_path):
    easy = [_assessment(f"easy-{pr}", pr=pr, passes="Banner shows Saved") for pr in range(20)]
    hard = [_assessment(f"hard-{pr}", pr=100 + pr, runner=CURSOR, passes="Fallback succeeds", actual="FAIL")
            for pr in range(20)]
    report = _score(tmp_path, *easy, *hard)
    assert report.effects[0].metric == "accuracy" and report.effects[0].clears_minimum
    assert _unpaired(tmp_path, *easy, *hard).reasons == ("no-overlap",)
    sparse = [_assessment(f"easy-cursor-{pr}", pr=200 + pr, runner=CURSOR) for pr in range(2)]
    sparse += [_assessment(f"hard-claude-{pr}", pr=300 + pr, passes="Fallback succeeds", actual="FAIL")
               for pr in range(2)]
    assert _score(tmp_path, *easy, *hard, *sparse).effects[0].clears_minimum
    verdict = _unpaired(tmp_path, *easy, *hard, *sparse)
    assert (verdict.verdict, verdict.reasons) == ("inconclusive", ("imprecise",))


def test_unpaired_fast_but_inaccurate_provider_cannot_win(tmp_path):
    fast = [_assessment(f"fast-{pr}", pr=pr, runner=CURSOR, created=90, actual="FAIL") for pr in range(40)]
    slow = [_assessment(f"slow-{pr}", pr=100 + pr, created=10) for pr in range(40)]
    report = _score(tmp_path, *fast, *slow)
    assert report.providers[CURSOR].p90_seconds < report.providers[CLAUDE].p50_seconds
    assert _unpaired(tmp_path, *fast, *slow).favors == CLAUDE
    quick = [_assessment(f"quick-{pr}", pr=pr, runner=CURSOR, created=90) for pr in range(2)]
    assert _unpaired(tmp_path, *quick, *slow[:2]).verdict == "inconclusive"


def test_comparison_rejects_identical_providers_and_invalid_effect():
    from lib.qa_provider_eval import compare_matched_pairs, compare_paired

    with pytest.raises(ValueError):
        compare_paired(compare_matched_pairs(_pairs(2)), CLAUDE, CLAUDE, 0.1)
    with pytest.raises(ValueError):
        compare_paired(compare_matched_pairs(_pairs(2)), CLAUDE, CURSOR, 0)


def _criteria(**changes):
    return {
        "frozen_at": "2026-12-01T00:00:00Z", "baseline": CLAUDE, "exploration": CURSOR,
        "min_reliability": 0.85, "min_accuracy": 0.9, "noninferiority_margin": 0.03,
        "min_useful_effect": 0.1, "alpha": 0.05, "power": 0.8, "icc": 0.2,
        "mean_cluster_size": 4, "baseline_reliability": 0.8, "baseline_accuracy": 0.9,
        **changes,
    }


def test_criteria_digest_is_canonical_and_binds_every_field():
    from lib.qa_provider_eval import criteria_digest, criteria_from_mapping

    raw = _criteria()
    frozen = criteria_from_mapping(raw)
    digest = criteria_digest(frozen)
    assert digest == "dcd11c93c16e41e5674a08c38a9a56abb46d4c5690e51898bea4b8e9a54b83f8"
    equivalent = _criteria(mean_cluster_size=4.0, frozen_at="2026-12-01T00:00:00+00:00")
    assert criteria_digest(criteria_from_mapping(dict(reversed(equivalent.items())))) == digest
    alternatives = {"frozen_at": UNTIL, "baseline": "local-docker", "exploration": "local-docker"}
    for key, value in raw.items():
        changed = alternatives[key] if key in alternatives else value + 0.01
        assert criteria_digest(replace(frozen, **{key: changed})) != digest
    with pytest.raises(FrozenInstanceError):
        frozen.alpha = 0.1


@pytest.mark.parametrize("changes", [
    {"unknown": 1}, {"frozen_at": None}, {"frozen_at": "2026-12-01T00:00:00"},
    {"frozen_at": "2026-12-01T01:00:00+01:00"}, {"baseline": CURSOR}, {"exploration": "unknown"},
    {"min_accuracy": 1}, {"min_reliability": 0}, {"noninferiority_margin": -0.1},
    {"min_useful_effect": 0}, {"alpha": "0.05"}, {"power": float("nan")},
    {"baseline_accuracy": 1.1}, {"baseline_reliability": False}, {"icc": -0.1}, {"icc": 1.1},
    {"icc": True}, {"mean_cluster_size": 0.9}, {"mean_cluster_size": float("inf")},
    {"mean_cluster_size": 10**400}, {"min_useful_effect": 0.85},
])
def test_criteria_reject_invalid_fields(changes):
    from lib.qa_provider_eval import criteria_from_mapping

    with pytest.raises(ValueError):
        criteria_from_mapping(_criteria(**changes))


def test_criteria_require_complete_mapping():
    from lib.qa_provider_eval import criteria_from_mapping

    incomplete = _criteria()
    del incomplete["alpha"]
    for raw in (None, [], incomplete):
        with pytest.raises(ValueError):
            criteria_from_mapping(raw)


def test_budget_matches_hand_computed_values_and_grows_with_icc():
    from lib.qa_provider_eval import criteria_digest, criteria_from_mapping, prospective_sample_budget

    criteria = criteria_from_mapping(_criteria())
    budget = prospective_sample_budget(criteria)
    assert budget.criteria_digest == criteria_digest(criteria)
    assert budget.design_effect == pytest.approx(1.6)
    assert (budget.first_return.assignments_per_arm, budget.first_return.prs_per_arm) == (470, 118)
    assert (budget.accuracy.assignments_per_arm, budget.accuracy.prs_per_arm) == (319, 80)
    assert (budget.assignments_per_arm, budget.prs_per_arm) == (470, 118)
    with pytest.raises(FrozenInstanceError):
        budget.prs_per_arm = 1

    independent = prospective_sample_budget(replace(criteria, icc=0))
    single = prospective_sample_budget(replace(criteria, mean_cluster_size=1))
    correlated = prospective_sample_budget(replace(criteria, icc=1))
    assert independent.assignments_per_arm == single.assignments_per_arm == single.prs_per_arm == 294
    assert independent.prs_per_arm == 74 < budget.prs_per_arm < correlated.prs_per_arm == 294
    assert prospective_sample_budget(replace(criteria, mean_cluster_size=5)).assignments_per_arm > 470
    assert prospective_sample_budget(replace(criteria, baseline_reliability=0.2)).first_return == budget.first_return
    assert prospective_sample_budget(replace(criteria, power=0.9)).prs_per_arm > 118
    assert prospective_sample_budget(replace(criteria, alpha=0.01)).prs_per_arm > 118
    harder = prospective_sample_budget(replace(criteria, baseline_accuracy=0.5))
    assert harder.assignments_per_arm == harder.accuracy.assignments_per_arm == 620
    assert harder.prs_per_arm == 155


@pytest.mark.parametrize("changes", [{"min_useful_effect": 1e-200}, {"mean_cluster_size": 1e308}])
def test_budget_rejects_unrepresentable_counts(changes):
    from lib.qa_provider_eval import criteria_from_mapping, prospective_sample_budget

    with pytest.raises(ValueError):
        prospective_sample_budget(criteria_from_mapping(_criteria(**changes)))


def test_budget_replay_preserves_source(tmp_path):
    from lib.qa_provider_eval import criteria_from_mapping, prospective_sample_budget

    source = tmp_path / "criteria.json"
    source.write_text(json.dumps(_criteria()))
    before = source.read_bytes(), source.stat().st_mtime_ns

    def replay():
        raw = json.loads(source.read_bytes())
        budget = prospective_sample_budget(criteria_from_mapping(raw))
        assert raw == _criteria()
        return json.dumps(asdict(budget), sort_keys=True)

    assert replay() == replay()
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before
    assert list(tmp_path.iterdir()) == [source]


def _exploration_criteria(**changes):
    from lib.qa_provider_eval import criteria_from_mapping

    raw = _criteria(frozen_at="1970-01-01T00:00:19Z", min_accuracy=0.85, noninferiority_margin=0.15,
                    min_useful_effect=0.4, mean_cluster_size=1)
    return criteria_from_mapping(raw | changes)


def _exploration_samples():
    return [_assessment(f"{runner}-{pr}", runner=runner, pr=pr, created=20 + pr)
            for runner in (CLAUDE, CURSOR) for pr in range(1, 24)]


def test_exploration_rule_requires_prospective_matching_criteria(tmp_path):
    from lib.qa_provider_eval import criteria_digest, evaluate_exploration_retention

    samples = _exploration_samples()
    samples[-1]["jobs"][0]["created_at"] = 20
    excluded = _assessment("never-launched", created=10)
    excluded["qa_lanes"].clear()
    report = _score(tmp_path, excluded, *samples, effect=0.4)
    criteria = _exploration_criteria()
    digest = criteria_digest(criteria)
    assert report.first_created_at == 20
    assert evaluate_exploration_retention(report, criteria, frozen_digest=digest).decision == "retain-exploration"

    for second in (20, 21):
        late = replace(criteria, frozen_at=f"1970-01-01T00:00:{second}Z")
        result = evaluate_exploration_retention(report, late, frozen_digest=criteria_digest(late))
        assert (result.decision, result.reasons) == ("inconclusive", ("criteria-after-collection",))

    swapped = replace(criteria, min_accuracy=0.8)
    result = evaluate_exploration_retention(report, swapped, frozen_digest=digest)
    assert (result.decision, result.reasons) == ("inconclusive", ("criteria-mismatch",))
    assert result.criteria_digest == criteria_digest(swapped) == result.budget.criteria_digest
    changed = replace(report, min_useful_effect=0.5)
    result = evaluate_exploration_retention(changed, criteria, frozen_digest=digest)
    assert (result.decision, result.reasons) == ("inconclusive", ("criteria-mismatch",))


def test_exploration_rule_retains_only_after_both_thresholds_clear(tmp_path):
    from lib.qa_provider_eval import criteria_digest, evaluate_exploration_retention

    report = _score(tmp_path, *_exploration_samples(), effect=0.4)
    low = report.providers[CURSOR].accuracy.low
    for changes in ({"min_accuracy": 0.9}, {"min_reliability": 0.9}, {"noninferiority_margin": 0.1}):
        criteria = _exploration_criteria(**changes)
        result = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
        assert (result.decision, result.reasons) == ("inconclusive", ("imprecise",))

    boundary = _exploration_criteria(min_accuracy=low, min_reliability=low, noninferiority_margin=1 - low)
    result = evaluate_exploration_retention(report, boundary, frozen_digest=criteria_digest(boundary))
    assert (result.decision, result.reasons) == ("retain-exploration", ())
    assert result.budget.prs_per_arm == 23
    assert result.observed == {runner: {"first_return": 23, "accuracy": 23} for runner in (CLAUDE, CURSOR)}


@pytest.mark.parametrize("metric", ["first_return", "accuracy"])
def test_exploration_rule_holds_for_clear_absolute_or_relative_failure(tmp_path, metric):
    from lib.qa_provider_eval import criteria_digest, evaluate_exploration_retention

    samples = _exploration_samples()
    if metric == "first_return":
        samples.extend(_assessment(f"blocked-{pr}", runner=CURSOR, pr=pr, result="BLOCKED") for pr in range(24, 70))
    else:
        for sample in samples[23:]:
            sample["truth"][0] = replace(sample["truth"][0], result="FAIL")
    report = _score(tmp_path, *samples, effect=0.4)
    for criteria in (_exploration_criteria(noninferiority_margin=0.99),
                     _exploration_criteria(min_reliability=0.01, min_accuracy=0.01)):
        result = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
        assert result.decision == "hold-exploration"
        reversed_arms = replace(criteria, baseline=CURSOR, exploration=CLAUDE)
        result = evaluate_exploration_retention(report, reversed_arms, frozen_digest=criteria_digest(reversed_arms))
        assert result.decision == "retain-exploration"


@pytest.mark.parametrize("index", [0, -1])
def test_exploration_rule_requires_scored_prs_in_each_arm(tmp_path, index):
    from lib.qa_provider_eval import criteria_digest, evaluate_exploration_retention

    criteria = _exploration_criteria()
    samples = _exploration_samples()
    samples[index]["truth"].clear()
    runner = samples[index]["jobs"][0]["detail"]["runner"]
    samples.append(_assessment("repeat", runner=runner, pr=2))
    report = _score(tmp_path, *samples, effect=0.4)
    assert report.providers[runner].accuracy.total == 23
    result = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
    assert (result.decision, result.reasons) == ("inconclusive", ("under-budget",))
    assert result.observed[runner] == {"first_return": 23, "accuracy": 22}


def test_exploration_rule_needs_both_providers_and_independent_truth(tmp_path):
    from lib.qa_provider_eval import criteria_digest, evaluate_exploration_retention

    criteria = _exploration_criteria()
    samples = _exploration_samples()
    for sample in samples:
        sample["truth"].clear()
    for group in (samples, _exploration_samples()[:23]):
        report = _score(tmp_path, *group, effect=0.4)
        result = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
        assert (result.decision, result.reasons) == ("inconclusive", ("no-traffic",))


def test_exploration_rule_deterministic_replay_no_writes(tmp_path):
    from lib.qa_provider_eval import criteria_digest, evaluate_exploration_retention, provider_report, render

    criteria = _exploration_criteria()
    digest = criteria_digest(criteria)
    inputs = _report_inputs(tmp_path, _exploration_samples())
    path = inputs["fixture"]
    before = path.read_bytes(), path.stat().st_mtime_ns

    def replay():
        report = provider_report(**inputs, min_useful_effect=criteria.min_useful_effect)
        original = render(report)
        result = evaluate_exploration_retention(report, criteria, frozen_digest=digest)
        assert render(report) == original
        assert set(asdict(result)) == {"decision", "reasons", "criteria_digest", "budget", "observed"}
        return json.dumps(asdict(result), sort_keys=True, allow_nan=False)

    assert replay() == replay()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list(tmp_path.iterdir()) == [path]


def _cli_files(tmp_path, samples):
    inputs = _report_inputs(tmp_path, samples)
    criteria = tmp_path / "criteria.json"
    criteria.write_text(json.dumps(asdict(_exploration_criteria())))
    for name in ("truth", "evidence"):
        (tmp_path / f"{name}.json").write_text(json.dumps([asdict(row) for row in inputs[name]]))
    args = ("--criteria", criteria, "--until", UNTIL, "--truth", tmp_path / "truth.json",
            "--evidence", tmp_path / "evidence.json", "--format", "json")
    return inputs["fixture"], args


def _cli_output(mode, *args):
    proc = cli(*args, mode=mode)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == redact(proc.stdout.decode()).encode()
    return proc.stdout


def test_cli_report_and_budget_json(tmp_path):
    from lib.qa_provider_eval import criteria_digest, prospective_sample_budget

    samples = _exploration_samples()
    samples[-1] = _assessment("private-run", pr=23, runner=CURSOR, result="FAIL", actual="FAIL")
    path, args = _cli_files(tmp_path, samples)
    criteria = _exploration_criteria()
    budget = json.loads(_cli_output("budget", "--criteria", tmp_path / "criteria.json", "--format", "json"))
    digest = budget["criteria_digest"]
    assert digest.replace(":", "") == criteria_digest(criteria)
    assert budget == asdict(prospective_sample_budget(criteria)) | {"criteria_digest": digest}

    def report(*extra):
        output = _cli_output("report", "--fixture", path, *args, *extra)
        assert b"private" not in output and b"operator" not in output and b"org/app" not in output
        return json.loads(output)

    data = report("--frozen-digest", digest)
    assert data == report() == report("--frozen-digest", criteria_digest(criteria))
    assert data["criteria"] == asdict(criteria)
    assert data["criteria_digest"] == data["exploration"]["criteria_digest"] == digest
    assert data["budget"] == data["exploration"]["budget"] == budget
    assert data["report"]["providers"][CURSOR]["outcomes"]["true_fail"] == 1
    assert data["exploration"]["decision"] == "retain-exploration"
    empty = json.loads(_cli_output("report", "--fixture", path, "--until", UNTIL,
                                   "--criteria", tmp_path / "criteria.json"))
    assert empty["exploration"]["reasons"] == ["no-traffic"]
    override = report("--min-useful-effect", "0.3")
    (tmp_path / "criteria.json").write_text(json.dumps(asdict(replace(criteria, min_accuracy=0.8))))
    for changed in (override, report("--frozen-digest", digest)):
        assert changed["exploration"]["decision"] == "inconclusive"
        assert changed["exploration"]["reasons"] == ["criteria-mismatch"]


def test_cli_report_holds_exploration_despite_all_passes(tmp_path):
    samples = _exploration_samples()
    for sample in samples:
        if sample["evidence"][0].runner == CURSOR:
            sample["truth"][0] = replace(sample["truth"][0], result="FAIL")
    path, args = _cli_files(tmp_path, samples)
    data = json.loads(_cli_output("report", "--fixture", path, *args))
    assert data["report"]["providers"][CURSOR]["outcomes"]["miss"] == 23
    assert data["exploration"]["decision"] == "hold-exploration"
    assert "accuracy-below-floor" in data["exploration"]["reasons"]


@pytest.mark.parametrize("name", ["criteria", "truth", "evidence"])
def test_cli_report_rejects_invalid_inputs_privately(tmp_path, name):
    path, args = _cli_files(tmp_path, [_assessment("job")])
    file = tmp_path / f"{name}.json"
    raw = json.loads(file.read_text())
    row = raw if name == "criteria" else raw[0]
    secret = "Bearer private-value"
    row[{"criteria": "baseline", "truth": "judged_by", "evidence": "runner"}[name]] = secret
    for content in (secret, json.dumps(raw)):
        file.write_text(content)
        proc = cli("--fixture", path, *args, mode="report")
        assert proc.returncode == 2 and not proc.stdout and b"private" not in proc.stderr


def test_cli_report_deterministic_replay(tmp_path):
    from tests.dashboard_test_support import add_telemetry

    sample = _assessment("job", result="FAIL", actual="FAIL", cost=2.5)
    path, args = _cli_files(tmp_path, [sample])
    db_path = tmp_path / "snapshot.db"
    make_db(db_path)
    with closing(sqlite3.connect(db_path)) as db:
        _insert_assessment(db, sample)
    add_telemetry(db_path, **sample["job_telemetry"][0])
    first = _cli_output("report", "--db", db_path, *args)
    assert first == _cli_output("report", "--db", db_path, *args)
    assert first == _cli_output("report", "--fixture", path, *args)
    assert json.loads(first)["report"]["providers"][CLAUDE]["cost_per_correct_usd"] == 2.5


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_cli_no_writes_to_source(tmp_path, journal):
    sample = _assessment("job")
    path, args = _cli_files(tmp_path, [sample])
    db_path = tmp_path / "snapshot.db"
    make_db(db_path)

    def snapshot():
        return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size, p.stat().st_mtime_ns)
                for p in tmp_path.iterdir()}

    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute(f"PRAGMA journal_mode={journal}").fetchone()[0] == journal.lower()
        _insert_assessment(db, sample)
        if journal == "WAL":
            for suffix in ("-wal", "-shm"):
                assert Path(f"{db_path}{suffix}").stat().st_size > 0
        before = snapshot()
        for source, file in (("--db", db_path), ("--fixture", path)):
            assert export(file, source=source)["jobs"]
            assert snapshot() == before
            result = json.loads(_cli_output("report", source, file, *args))
            assert result["report"]["providers"][CLAUDE]["accuracy"]["successes"] == 1
            assert snapshot() == before
        _cli_output("budget", "--criteria", tmp_path / "criteria.json")
        assert snapshot() == before


def test_cli_report_loaders_preserve_run_and_audit_identity():
    from lib.qa_audit import Gap
    from lib.qa_provider_eval import evidence_from_rows, truth_from_rows

    sample = _assessment("MixedCase", result="FAIL")
    audit = sample["evidence"][0]
    ruling = sample["truth"][0]
    identity = asdict(audit.identity) | {"repo": " ORG/APP ", "head": "A" * 40, "base_commit": "B" * 40}
    assert truth_from_rows([asdict(ruling) | {"identity": identity}])[0] == ruling
    assert evidence_from_rows([asdict(audit) | {"identity": identity}])[0] == audit
    gap = Gap("head-moved", None, 1, "private detail")
    moved = {"identity": identity | {"current_head": "C" * 40}, "audit": [asdict(gap)],
             "scenarios": {"qa-1": None}, "result": None}
    loaded = evidence_from_rows([asdict(audit) | moved])[0]
    assert loaded.identity.current_head == "c" * 40 and loaded.moved
    assert loaded.gaps == (gap,) and loaded.scenarios == {"qa-1": None}
    unknown = asdict(ruling) | {"result": None, "in_assigned_scope": None}
    del unknown["case_hash"]
    assert truth_from_rows([unknown])[0] == replace(ruling, result=None, case_hash=None, in_assigned_scope=None)


def test_cli_report_loaders_reject_malformed_rows():
    from lib.qa_provider_eval import evidence_from_rows, truth_from_rows

    sample = _assessment("job", result="FAIL")
    evidence = asdict(sample["evidence"][0])
    truth = asdict(sample["truth"][0])
    for load, row in ((evidence_from_rows, evidence), (truth_from_rows, truth)):
        for invalid in (row, [None], [{}], [row | {"extra": 1}], [row | {"identity": {}}],
                        [row | {"identity": row["identity"] | {"extra": 1}}]):
            with pytest.raises(ValueError):
                load(invalid)
    for field, invalid in (("scenario_id", " "), ("case_hash", ""), ("judged_by", None), ("result", "BLOCKED"),
                           ("judged_at", True), ("judged_at", float("inf")), ("in_assigned_scope", 1)):
        with pytest.raises(ValueError):
            truth_from_rows([truth | {field: invalid}])
    attribution = evidence["scenarios"]["qa-1"]
    gap = {"kind": "scenario-missing", "lane": None, "scenario": "qa-1", "detail": "missing"}
    for invalid in ({"result": "verified"}, {"runner": ""}, {"scenarios": []}, {"scenarios": {"": None}},
                    {"audit": "ok"}, {"audit": [{}]}, {"audit": [gap | {"kind": "unknown"}]},
                    {"audit": [gap | {"lane": True}]}):
        with pytest.raises(ValueError):
            evidence_from_rows([evidence | invalid])
    for invalid in ("PASS", {}, attribution | {"cause": "bad"}, attribution | {"role": "bad"},
                    attribution | {"observation": None}, attribution | {"extra": 1}):
        with pytest.raises(ValueError):
            evidence_from_rows([evidence | {"scenarios": {"qa-1": invalid}}])


def test_non_provider_outcomes_separate_labels_from_provider_failures(tmp_path):
    from lib.qa_provider_eval import provider_report

    passed = _assessment("passed", pr=1)
    blocked = _assessment("blocked", pr=2, result="BLOCKED")
    blocked["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=81)
    unreported = _assessment("unreported", pr=3)
    unreported["qa_runs"].clear()
    unreported["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=82)

    cancel_no_lanes = _assessment("cancel-no-lanes", pr=4)
    cancel_no_lanes["qa_runs"][0].update(state="cancelled", result=None, reason="new-head")
    cancel_no_lanes["qa_lanes"].clear()

    cancel_pending_head = _assessment("cancel-pending-head", pr=5)
    cancel_pending_head["qa_runs"][0].update(state="cancelled", result=None, reason="new-head")
    cancel_pending_head["qa_lanes"][0].pop("agent_id")
    cancel_pending_head["qa_lanes"][0].update(state="cancelled", launch_called_at=None)

    cancel_base_only = _assessment("cancel-base-only", pr=6)
    cancel_base_only["qa_runs"][0].update(state="cancelled", result=None, reason="new-head")
    cancel_base_only["qa_lanes"][0].update(kind="base-check", launch_called_at=81)

    cancel_future_launch = _assessment("cancel-future-launch", pr=7)
    cancel_future_launch["qa_runs"][0].update(state="cancelled", result=None, reason="new-head")
    cancel_future_launch["qa_lanes"][0].pop("agent_id")
    cancel_future_launch["qa_lanes"][0].update(state="cancelled", launch_called_at=105)

    cancel_after_launch = _assessment("cancel-after-launch", pr=8)
    cancel_after_launch["qa_runs"][0].update(state="cancelled", result=None, reason="new-head")
    cancel_after_launch["qa_lanes"][0].pop("agent_id")
    cancel_after_launch["qa_lanes"][0].update(state="cancelled", launch_called_at=81)

    cancel_after_accept = _assessment("cancel-after-accept", pr=9)
    cancel_after_accept["qa_runs"][0].update(state="cancelled", result=None, reason="new-head")

    samples = [
        passed, blocked, unreported,
        cancel_no_lanes, cancel_pending_head, cancel_base_only, cancel_future_launch,
        cancel_after_launch, cancel_after_accept,
    ]
    rows = {key: [row for sample in samples for row in sample[key]] for key in samples[0]}
    truth, evidence = rows.pop("truth"), rows.pop("evidence")
    no_scenarios_run = {
        "run_id": "run-no-scenarios", "repo": "org/app", "ticket_id": "10", "head": "a" * 40,
        "round": 1, "attempt": 1, "scope": "none", "runner": CLAUDE, "arm": "primary",
        "job_id": None, "state": "reported", "result": None, "reason": "qa-no-scenarios",
        "started_at": 50, "finished_at": 50,
    }
    future_no_scenarios = dict(no_scenarios_run, run_id="run-future-no-scenarios", ticket_id="11",
                               started_at=101, finished_at=101)
    not_required = dict(no_scenarios_run, run_id="run-not-required", ticket_id="12", reason="qa-not-required")
    rows["qa_runs"].extend([no_scenarios_run, future_no_scenarios, not_required])

    path = fixture(tmp_path, **rows)
    report = provider_report(
        fixture=path, until=datetime.fromisoformat(UNTIL), limit=100,
        min_useful_effect=0.1, evidence=evidence, truth=truth,
    )
    score = report.providers[CLAUDE]
    assert (score.first_return.successes, score.first_return.total) == (1, 3)
    assert (score.accuracy.successes, score.accuracy.total) == (1, 1)
    assert report.excluded == {
        "blocked": 1,
        "cancelled": 2,
        "cancelled-before-launch": 4,
        "no-scenarios": 1,
        "unreported": 1,
    }
    assert "unknown-assignment" not in report.excluded

    from lib import telemetry

    db_path = tmp_path / "outcomes.db"
    make_db(db_path)
    with closing(sqlite3.connect(db_path)) as db:
        telemetry.ensure_table(db)
        for sample in samples:
            assignment = sample["jobs"][0]
            job_row = dict(
                assignment, dedupe_key=assignment["id"], recipient="qa", source_comment_id="private",
                timeout_seconds=900, generation=1, last_activity_at=98,
            )
            vals = [json.dumps(v) if isinstance(v, dict) else v for v in job_row.values()]
            db.execute(f"INSERT INTO jobs ({','.join(job_row)}) VALUES ({','.join('?' for _ in job_row)})", vals)
            for run_row in sample["qa_runs"]:
                full_run = dict(run_row, repo=assignment["repo"], ticket_id=assignment["ticket_id"], arm="primary")
                db.execute(
                    f"INSERT INTO qa_runs ({','.join(full_run)}) VALUES ({','.join('?' for _ in full_run)})",
                    list(full_run.values()),
                )
            for lane_row in sample["qa_lanes"]:
                full_lane = dict(
                    lane_row, run_id="run-" + assignment["id"], lane_no=1,
                    scenarios='["qa-1"]', commit_sha=assignment["head"], base_commit="b" * 40,
                )
                db.execute(
                    f"INSERT INTO qa_lanes ({','.join(full_lane)}) VALUES ({','.join('?' for _ in full_lane)})",
                    list(full_lane.values()),
                )
            usage = dict(
                sample["job_telemetry"][0], bot="claude-bot", harness="claude",
                repo=assignment["repo"], started_at=80, last_event_at=98, elapsed_seconds=18.0,
                events=1, turns=1, tool_calls="{}", files_touched=0, commands=0, test_runs=0,
                tokens_in=0, tokens_cached=0, tokens_out=0, steps="[]",
            )
            db.execute(
                f"INSERT INTO job_telemetry ({','.join(usage)}) VALUES ({','.join('?' for _ in usage)})",
                list(usage.values()),
            )
        for jobless in (no_scenarios_run, future_no_scenarios, not_required):
            db.execute(
                f"INSERT INTO qa_runs ({','.join(jobless)}) VALUES ({','.join('?' for _ in jobless)})",
                list(jobless.values()),
            )
        db.commit()
    before = db_path.read_bytes()
    db_report = provider_report(
        db=db_path, until=datetime.fromisoformat(UNTIL), limit=100,
        min_useful_effect=0.1, evidence=evidence, truth=truth,
    )
    assert db_report == report
    assert db_path.read_bytes() == before

    scoped_none = _assessment("scoped-none", pr=13, scope="none")
    scoped_none["qa_runs"][0].update(scope="none", result=None, reason="qa-no-scenarios")
    scoped_none["qa_lanes"].clear()
    scoped_report = _score(tmp_path, passed, scoped_none)
    assert scoped_report.excluded == {"no-scenarios": 1}
    assert (scoped_report.providers[CLAUDE].first_return.total, scoped_report.providers[CLAUDE].accuracy.total) == (1, 1)


def test_graded_accuracy_stays_separate_from_reliability_when_rankings_diverge(tmp_path):
    claude_samples = [
        _assessment(f"claude-{i}", pr=i, runner=CLAUDE, result="PASS", actual="PASS" if i == 0 else "FAIL")
        for i in range(4)
    ]
    extra = _case("qa-2", passes="Second scenario passes")
    claude_samples[0]["jobs"][0]["detail"]["scenarios"].append(extra.id)
    claude_samples[0]["jobs"][0]["detail"]["live"].append(extra.canonical_payload())
    claude_samples[0]["evidence"][0].scenarios[extra.id] = "verified"
    claude_samples[0]["truth"].append(
        replace(claude_samples[0]["truth"][0], scenario_id=extra.id, case_hash=extra.fingerprint(), result="FAIL")
    )
    cursor_good = [
        _assessment("cursor-0", pr=10, runner=CURSOR, result="PASS", actual="PASS"),
        _assessment("cursor-1", pr=11, runner=CURSOR, result="FAIL", actual="FAIL"),
    ]
    cursor_failed = []
    for i in range(2):
        failed = _assessment(f"cursor-fail-{i}", pr=12 + i, runner=CURSOR, result="BLOCKED")
        failed["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=81)
        cursor_failed.append(failed)

    report = _score(tmp_path, *claude_samples, *cursor_good, *cursor_failed)
    claude, cursor = report.providers[CLAUDE], report.providers[CURSOR]
    assert claude.first_return.rate == 1.0 and cursor.first_return.rate == 0.5
    assert claude.first_return.rate > cursor.first_return.rate
    assert claude.accuracy.rate == 0.2 and cursor.accuracy.rate == 1.0
    assert cursor.accuracy.rate > claude.accuracy.rate
    assert claude.evidence_valid.rate == 1.0 and cursor.evidence_valid.rate == 1.0
    assert (claude.first_return.total, claude.evidence_valid.total) == (4, 4)
    assert (claude.accuracy.successes, claude.accuracy.total) == (1, 5)
    assert (cursor.accuracy.successes, cursor.accuracy.total) == (2, 2)


def test_unpaired_verdict_guards_reliability_evidence_validity_and_uncertainty(tmp_path):
    from lib.qa_audit import AskedScenario, audit
    from lib.qa_provider_eval import compare_unpaired, provider_report

    def eval_unpaired(samples, *, left=CLAUDE, right=CURSOR, effect=0.1):
        inputs = _report_inputs(tmp_path, samples)
        inputs["limit"] = max(200, len(samples))
        return compare_unpaired(provider_report(**inputs, min_useful_effect=effect), left, right)

    base = (
        [_assessment(f"claude-{pr}", pr=pr, runner=CLAUDE, actual="PASS") for pr in range(40)]
        + [_assessment(f"cursor-{pr}", pr=100 + pr, runner=CURSOR, actual="FAIL") for pr in range(40)]
    )
    ok = eval_unpaired(base)
    assert (ok.design, ok.verdict, ok.favors, ok.reasons) == ("unpaired", "difference", CLAUDE, ())
    mirrored = eval_unpaired(base, left=CURSOR, right=CLAUDE)
    assert (mirrored.verdict, mirrored.favors, mirrored.reasons) == ("difference", CLAUDE, ())

    blocked_claude = []
    for pr in range(200, 220):
        s = _assessment(f"claude-blocked-{pr}", pr=pr, runner=CLAUDE, result="BLOCKED")
        s["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=81)
        blocked_claude.append(s)
    behind_rel = eval_unpaired(base + blocked_claude)
    assert (behind_rel.verdict, behind_rel.favors, behind_rel.reasons) == ("inconclusive", None, ("first_return-behind",))
    assert eval_unpaired(base + blocked_claude, left=CURSOR, right=CLAUDE).reasons == ("first_return-behind",)

    blocked_both = []
    for runner, offset in ((CLAUDE, 300), (CURSOR, 400)):
        for pr in range(offset, offset + 15):
            s = _assessment(f"{runner}-blocked-{pr}", pr=pr, runner=runner, result="BLOCKED")
            s["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=81)
            blocked_both.append(s)
    imprecise_rel = eval_unpaired(base + blocked_both)
    assert (imprecise_rel.verdict, imprecise_rel.favors, imprecise_rel.reasons) == (
        "inconclusive", None, ("first_return-imprecise",),
    )

    gaps = audit([], [AskedScenario("qa-1", "after", "output")], start_commit="a", current_head="a")
    dirty_claude = []
    for pr in range(500, 520):
        s = _assessment(f"claude-dirty-{pr}", pr=pr, runner=CLAUDE)
        s["evidence"][0] = replace(s["evidence"][0], audit=gaps)
        s["truth"].clear()
        dirty_claude.append(s)
    behind_ev = eval_unpaired(base + dirty_claude)
    assert (behind_ev.verdict, behind_ev.favors, behind_ev.reasons) == ("inconclusive", None, ("evidence_valid-behind",))
    assert eval_unpaired(base + dirty_claude, left=CURSOR, right=CLAUDE).reasons == ("evidence_valid-behind",)

    dirty_both = []
    for runner, offset in ((CLAUDE, 600), (CURSOR, 700)):
        for pr in range(offset, offset + 15):
            s = _assessment(f"{runner}-dirty-{pr}", pr=pr, runner=runner)
            s["evidence"][0] = replace(s["evidence"][0], audit=gaps)
            s["truth"].clear()
            dirty_both.append(s)
    imprecise_ev = eval_unpaired(base + dirty_both)
    assert (imprecise_ev.verdict, imprecise_ev.favors, imprecise_ev.reasons) == (
        "inconclusive", None, ("evidence_valid-imprecise",),
    )

    small_imprecise = eval_unpaired(base[:20] + base[40:60])
    assert small_imprecise.verdict == "inconclusive"
    assert small_imprecise.favors is None
    assert set(small_imprecise.reasons) == {"first_return-imprecise", "evidence_valid-imprecise"}


def test_paired_verdict_guards_reliability_evidence_validity_and_uncertainty():
    base = _pairs(40, cursor="FAIL", evidence_valid=True)
    ok = _paired(base)
    assert (ok.design, ok.verdict, ok.favors, ok.reasons) == ("paired", "difference", CLAUDE, ())
    mirrored = _paired(base, left=CURSOR, right=CLAUDE)
    assert (mirrored.verdict, mirrored.favors, mirrored.reasons) == ("difference", CLAUDE, ())

    blocked_claude = _pairs(20, claude="BLOCKED", cursor="PASS", truth=None, start=100, evidence_valid=True)
    behind_rel = _paired(base, blocked_claude)
    assert (behind_rel.verdict, behind_rel.favors, behind_rel.reasons) == ("inconclusive", None, ("first_return-behind",))
    assert _paired(base, blocked_claude, left=CURSOR, right=CLAUDE).reasons == ("first_return-behind",)

    blocked_both = _pairs(15, claude="BLOCKED", cursor="BLOCKED", truth=None, start=200)
    imprecise_rel = _paired(base, blocked_both)
    assert (imprecise_rel.verdict, imprecise_rel.favors, imprecise_rel.reasons) == (
        "inconclusive", None, ("first_return-imprecise",),
    )

    dirty_claude = [
        replace(c, evidence_valid=False) if c.runner == CLAUDE and int(c.ticket_id) < 15 else c
        for c in base
    ]
    behind_ev = _paired(dirty_claude)
    assert (behind_ev.verdict, behind_ev.favors, behind_ev.reasons) == ("inconclusive", None, ("evidence_valid-behind",))
    assert _paired(dirty_claude, left=CURSOR, right=CLAUDE).reasons == ("evidence_valid-behind",)

    dirty_both = [replace(c, evidence_valid=False) if int(c.ticket_id) < 10 else c for c in base]
    imprecise_ev = _paired(dirty_both)
    assert (imprecise_ev.verdict, imprecise_ev.favors, imprecise_ev.reasons) == (
        "inconclusive", None, ("evidence_valid-imprecise",),
    )

    unmeasured_ev = [replace(c, evidence_valid=None) for c in base]
    assert _paired(unmeasured_ev).reasons == ("evidence_valid-unmeasured",)

    zero_ev = [replace(c, evidence_valid=False) for c in base]
    assert _paired(zero_ev).reasons == ("evidence_valid-invalid",)

    small_imprecise = _paired(_pairs(20, cursor="FAIL", evidence_valid=True))
    assert small_imprecise.verdict == "inconclusive"
    assert small_imprecise.favors is None
    assert set(small_imprecise.reasons) == {"first_return-imprecise", "evidence_valid-imprecise"}

    cancelled = [replace(c, state="cancelled", result=None) for c in _pairs(20, truth=None, start=300)]
    assert _paired(base, cancelled).favors == CLAUDE



def _scenario(sample, qa_id, *, actual="PASS", graded=True):
    extra = _case(qa_id, passes=f"{qa_id} passes")
    detail = sample["jobs"][0]["detail"]
    detail["scenarios"].append(extra.id)
    detail["live"].append(extra.canonical_payload())
    sample["evidence"][0].scenarios[extra.id] = "verified"
    if graded:
        sample["truth"].append(replace(sample["truth"][0], scenario_id=extra.id, case_hash=extra.fingerprint(),
                                       result=actual))
    return sample


def _timeout(sample):
    sample["qa_runs"][0]["result"] = "BLOCKED"
    sample["qa_lanes"][0].update(state="timed-out", reason="no-result-in-time", launch_called_at=81)
    return sample


def _ungraded(sample):
    sample["truth"].clear()
    return sample


def _yield_counts(metrics):
    y = metrics.verified_yield
    return (y.eligible, y.first_returns, y.usable_evidence, y.independently_graded, y.verified_correct,
            y.ungraded_possible)


def test_assignment_yield_counts_multi_scenario_once_and_keeps_exclusions_visible(tmp_path):
    correct = _scenario(_assessment("correct", pr=1), "qa-2")
    missed = _scenario(_assessment("missed", pr=2), "qa-2", actual="FAIL")
    ungraded = _scenario(_assessment("ungraded", pr=3), "qa-2", graded=False)
    mixed = _scenario(_scenario(_assessment("mixed", pr=4), "qa-2", actual="FAIL"), "qa-3", graded=False)
    unproven = _scenario(_assessment("unproven", pr=5), "qa-2")
    unproven["evidence"].clear()
    gap = _scenario(_assessment("gap", pr=6), "qa-2")
    gap["truth"].append(replace(gap["truth"][0], scenario_id="qa-9", in_assigned_scope=False))
    retry = _assessment("retry", pr=1, attempt=2, created=30)
    relaunched = _scenario(_assessment("relaunched", pr=7), "qa-2")
    first_lane = relaunched["qa_lanes"][0]
    first_lane.update(state="dropped", reason="wrong-method")
    relaunched["qa_lanes"].append(dict(first_lane, lane_id="relaunched-2", attempt=2, state="reported", reason=None,
                                       started_at=91, finished_at=96))
    timeout = _timeout(_scenario(_assessment("timeout", pr=8), "qa-2"))
    never = _assessment("never", pr=9)
    never["qa_lanes"].clear()
    never["qa_runs"].clear()
    fallback = _scenario(_assessment("fallback", pr=10), "qa-2")
    fallback["jobs"][0]["detail"]["assignment"]["selected"]["runner"] = CURSOR
    fallback["truth"] = [replace(row, judged_by=CLAUDE) for row in fallback["truth"]]

    report = _score(tmp_path, correct, missed, ungraded, mixed, unproven, gap, retry, relaunched, timeout, never,
                    fallback)
    claude, cursor = report.providers[CLAUDE], report.providers[CURSOR]
    assert _yield_counts(claude) == (8, 7, 6, 4, 2, 1)
    assert (claude.verified_yield.confirmed.successes, claude.verified_yield.confirmed.total) == (2, 8)
    assert (claude.verified_yield.possible.successes, claude.verified_yield.possible.total) == (3, 8)
    assert claude.verified_yield.confirmed.n_clusters == 8
    assert claude.first_return.total == 8 and claude.evidence_valid.successes == 6
    assert (claude.assignment_retries, claude.lane_retries, claude.fallbacks) == (1, 1, 0)
    assert claude.outcomes == {"coverage_gap": 1, "miss": 2, "true_pass": 7, "unproven": 2, "unscored": 2}
    assert _yield_counts(cursor) == (1, 1, 1, 0, 0, 1)
    assert cursor.fallbacks == 1 and cursor.outcomes == {"unscored": 2}
    assert report.excluded == {"blocked": 1, "coverage_gap": 1, "lane-retry": 1, "never-launched": 1, "retry": 1,
                               "unproven": 2, "unscored": 4}


def _yield_cohort(a, b, *, a_missing="timeout", correct=112, start=0):
    samples = []
    for i in range(150):
        sample = _assessment(f"a-{i}", pr=start + i, runner=a)
        if i >= correct:
            sample = _timeout(sample) if a_missing == "timeout" else _ungraded(sample)
        samples.append(sample)
    for i in range(150):
        samples.append(_assessment(f"b-{i}", pr=start + 1000 + i, runner=b, actual="PASS" if i < 118 else "FAIL"))
    return samples


def _report_at_scale(tmp_path, samples, effect=0.1):
    from lib.qa_provider_eval import provider_report

    inputs = _report_inputs(tmp_path, samples)
    inputs["limit"] = 400
    return provider_report(**inputs, min_useful_effect=effect)


def test_verified_yield_bounds_for_timeouts_missing_grades_and_mirrored_labels(tmp_path):
    from lib.qa_provider_eval import compare_unpaired

    def rates(metrics):
        y = metrics.verified_yield
        return (y.confirmed.successes, y.confirmed.total, y.possible.successes, y.possible.total,
                metrics.accuracy.successes, metrics.accuracy.total)

    timed_out = _report_at_scale(tmp_path, _yield_cohort(CLAUDE, CURSOR))
    assert rates(timed_out.providers[CLAUDE]) == (112, 150, 112, 150, 112, 112)
    assert rates(timed_out.providers[CURSOR]) == (118, 150, 118, 150, 118, 150)
    assert timed_out.providers[CLAUDE].verified_yield.ungraded_possible == 0
    yield_effect = next(e for e in timed_out.effects if e.metric == "verified_yield")
    accuracy_effect = next(e for e in timed_out.effects if e.metric == "accuracy")
    assert yield_effect.delta == pytest.approx(-6 / 150) and accuracy_effect.delta == pytest.approx(1 - 118 / 150)
    verdict = compare_unpaired(timed_out, CLAUDE, CURSOR)
    assert verdict.reasons == ("first_return-behind", "verified_yield-behind")

    missing = _report_at_scale(tmp_path, _yield_cohort(CLAUDE, CURSOR, a_missing="ungraded"))
    a, b = missing.providers[CLAUDE], missing.providers[CURSOR]
    assert rates(a) == (112, 150, 150, 150, 112, 112)
    assert a.verified_yield.ungraded_possible == 38
    assert (a.first_return.rate, a.evidence_valid.rate) == (b.first_return.rate, b.evidence_valid.rate) == (1, 1)
    assert a.verified_yield.possible.low > b.verified_yield.possible.high
    assert a.verified_yield.confirmed.low < b.verified_yield.confirmed.low

    mirrored = _report_at_scale(tmp_path, _yield_cohort(CURSOR, CLAUDE, a_missing="ungraded"))
    assert mirrored.providers[CURSOR] == a and mirrored.providers[CLAUDE] == b
    for original, swapped in zip(missing.effects, mirrored.effects, strict=True):
        assert (swapped.metric, swapped.left, swapped.right) == (original.metric, CLAUDE, CURSOR)
        assert (swapped.delta, swapped.low, swapped.high) == pytest.approx(
            (-original.delta, -original.high, -original.low))
    for report, left, right in ((missing, CLAUDE, CURSOR), (mirrored, CURSOR, CLAUDE)):
        forward, backward = compare_unpaired(report, left, right), compare_unpaired(report, right, left)
        assert (forward.verdict, forward.favors, forward.reasons) == ("inconclusive", None, ("missing-grades",))
        assert (backward.verdict, backward.favors, backward.reasons) == ("inconclusive", None, ("missing-grades",))
        assert [e.delta for e in forward.effects] == pytest.approx([-e.delta for e in backward.effects])


def _yield_criteria(**changes):
    return _criteria(frozen_at="1970-01-01T00:00:19Z", min_reliability=0.6, min_accuracy=0.6,
                     noninferiority_margin=0.05, mean_cluster_size=1, baseline_reliability=0.99,
                     baseline_accuracy=0.99, **changes)


def test_missing_grades_render_inconclusive_decision_on_replay_and_preserve_controls(tmp_path):
    def evaluate(samples, criteria, name):
        root = tmp_path / name
        root.mkdir()
        inputs = _report_inputs(root, samples)
        (root / "criteria.json").write_text(json.dumps(criteria))
        for key in ("truth", "evidence"):
            (root / f"{key}.json").write_text(json.dumps([asdict(row) for row in inputs[key]]))

        def snapshot():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}

        before = snapshot()
        args = ("--fixture", inputs["fixture"], "--until", UNTIL, "--limit", "400", "--criteria",
                root / "criteria.json", "--truth", root / "truth.json", "--evidence", root / "evidence.json")
        first = _cli_output("report", *args)
        assert first == _cli_output("report", *args)
        assert snapshot() == before
        return json.loads(first)

    for trial, control in ((CURSOR, CLAUDE), (CLAUDE, CURSOR)):
        criteria = _yield_criteria(baseline=control, exploration=trial)
        for a, b, name in ((trial, control, "retain"), (control, trial, "hold")):
            data = evaluate(_yield_cohort(a, b, a_missing="ungraded"), criteria, f"{trial}-{name}")
            ours, theirs = data["report"]["providers"][a], data["report"]["providers"][b]
            assert (ours["accuracy"]["successes"], ours["accuracy"]["total"]) == (112, 112)
            assert (theirs["accuracy"]["successes"], theirs["accuracy"]["total"]) == (118, 150)
            assert ours["first_return"]["rate"] == theirs["first_return"]["rate"] == 1
            assert ours["evidence_valid"]["rate"] == theirs["evidence_valid"]["rate"] == 1
            bounds = ours["verified_yield"]
            assert (bounds["confirmed"]["successes"], bounds["possible"]["successes"]) == (112, 150)
            assert 0 < bounds["confirmed"]["low"] < bounds["confirmed"]["rate"] < bounds["confirmed"]["high"]
            accuracy = next(e for e in data["comparison"]["effects"] if e["metric"] == "accuracy")
            assert accuracy["clears_minimum"]
            for decision in (data["comparison"]["verdict"], data["exploration"]["decision"]):
                assert decision == "inconclusive"
            assert data["comparison"]["reasons"] == data["exploration"]["reasons"] == ["missing-grades"]

            control_data = evaluate(_yield_cohort(a, b, correct=150), criteria, f"{trial}-{name}-control")
            comparison = control_data["comparison"]
            assert (comparison["verdict"], comparison["favors"], comparison["reasons"]) == ("difference", a, [])
            expected = ("retain-exploration", []) if name == "retain" else ("hold-exploration", ["accuracy-inferior"])
            assert (control_data["exploration"]["decision"], control_data["exploration"]["reasons"]) == expected


def test_missing_grades_that_can_breach_the_quality_floor_leave_the_decision_inconclusive(tmp_path):
    from lib.qa_provider_eval import criteria_digest, criteria_from_mapping, evaluate_exploration_retention

    def decide(samples, **changes):
        criteria = criteria_from_mapping(_yield_criteria() | changes)
        report = _report_at_scale(tmp_path, samples)
        decision = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
        return decision.decision, decision.reasons

    loose = dict(min_accuracy=0.9, noninferiority_margin=0.2)
    assert decide(_yield_cohort(CURSOR, CLAUDE, a_missing="ungraded", start=1), **loose) == (
        "inconclusive", ("missing-grades",))
    assert decide(_yield_cohort(CURSOR, CLAUDE, correct=150, start=1), **loose) == ("retain-exploration", ())
    unreliable = _yield_cohort(CURSOR, CLAUDE, a_missing="ungraded", start=1)
    unreliable[120:150] = [_timeout(sample) for sample in unreliable[120:150]]
    assert decide(unreliable, **loose, min_reliability=0.95) == ("hold-exploration", ("first_return-below-floor",))


def test_missing_scenario_grades_that_can_breach_the_accuracy_floor_leave_the_decision_inconclusive(tmp_path):
    from lib.qa_provider_eval import criteria_digest, criteria_from_mapping, evaluate_exploration_retention

    def decide(samples):
        criteria = criteria_from_mapping(_yield_criteria() | dict(min_accuracy=0.65, noninferiority_margin=0.2))
        report = _report_at_scale(tmp_path, samples)
        decision = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
        return report.providers[CURSOR], (decision.decision, decision.reasons)

    def cohort(result=None):
        samples = _yield_cohort(CURSOR, CLAUDE, correct=150, start=1)
        for sample in samples[112:150]:
            for qa_id in ("qa-2", "qa-3", "qa-4"):
                _scenario(sample, qa_id, actual=result or "PASS")
            if result is None:
                sample["truth"].clear()
            else:
                sample["truth"][0] = replace(sample["truth"][0], result=result)
        return samples

    trial, decision = decide(cohort())
    assert (trial.verified_yield.confirmed.successes, trial.verified_yield.possible.successes) == (112, 150)
    assert (trial.accuracy_confirmed.successes, trial.accuracy_confirmed.total) == (112, 264)
    assert (trial.accuracy_possible.successes, trial.accuracy_possible.total) == (264, 264)
    assert decision == ("inconclusive", ("missing-grades",))
    assert decide(cohort("PASS"))[1] == ("retain-exploration", ())
    failed, decision = decide(cohort("FAIL"))
    assert (failed.accuracy.successes, failed.accuracy.total) == (112, 264)
    assert decision == ("hold-exploration", ("accuracy-below-floor",))


def test_baseline_only_missing_grades_keep_the_graded_accuracy_floor(tmp_path):
    from lib.qa_provider_eval import criteria_digest, criteria_from_mapping, evaluate_exploration_retention

    samples = _yield_cohort(CLAUDE, CURSOR, a_missing="ungraded")[:150]
    for i in range(150):
        sample = _assessment(f"b-{i}", pr=1000 + i, runner=CURSOR)
        samples.append(_timeout(sample) if i >= 120 else sample)
    criteria = criteria_from_mapping(_yield_criteria() | dict(min_accuracy=0.9, noninferiority_margin=0.4))
    report = _report_at_scale(tmp_path, samples)
    trial = report.providers[CURSOR]
    assert report.providers[CLAUDE].verified_yield.ungraded_possible == 38
    assert trial.verified_yield.ungraded_possible == 0
    assert trial.verified_yield.possible.high < 0.9 <= trial.accuracy.low
    decision = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
    assert (decision.decision, decision.reasons) == ("retain-exploration", ())


def test_possible_accuracy_credits_each_supported_scenario_in_an_invalid_return(tmp_path):
    from lib.qa_provider_eval import criteria_digest, criteria_from_mapping, evaluate_exploration_retention

    def decide(missing=None):
        samples = _yield_cohort(CURSOR, CLAUDE, correct=150, start=1)
        for i in [*range(90, 150), *range(240, 300)]:
            samples[i]["evidence"][0].scenarios["qa-1"] = None
            for qa_id in ("qa-2", "qa-3", "qa-4"):
                _scenario(samples[i], qa_id, actual=missing or "PASS")
            if missing is None and i < 150:
                del samples[i]["truth"][1:]
        criteria = criteria_from_mapping(_yield_criteria() | dict(min_accuracy=0.72, noninferiority_margin=0.4))
        report = _report_at_scale(tmp_path, samples)
        decision = evaluate_exploration_retention(report, criteria, frozen_digest=criteria_digest(criteria))
        return report.providers[CURSOR], (decision.decision, decision.reasons)

    trial, decision = decide()
    assert trial.verified_yield.usable_evidence == 90 and trial.verified_yield.ungraded_possible == 0
    assert (trial.accuracy_possible.successes, trial.accuracy_possible.total) == (270, 330)
    assert decision == ("inconclusive", ("missing-grades",))
    assert decide("PASS")[1] == ("retain-exploration", ())
    assert decide("FAIL")[1] == ("hold-exploration", ("accuracy-below-floor",))


def test_paired_verdict_never_treats_missing_evidence_grades_as_valid():
    from lib.qa_provider_eval import candidate_from_rows, compare_matched_pairs

    ungraded = _pairs(40, cursor="FAIL")
    for groups, left, right in (
        ((ungraded,), CLAUDE, CURSOR),
        ((ungraded,), CURSOR, CLAUDE),
        ((_pairs(40, cursor="FAIL", swap=True),), CLAUDE, CURSOR),
    ):
        verdict = _paired(*groups, left=left, right=right)
        assert (verdict.verdict, verdict.favors, verdict.reasons) == (
            "inconclusive", None, ("evidence_valid-unmeasured",),
        )

    graded = _pairs(40, cursor="FAIL", evidence_valid=True)
    ungraded_report, graded_report = compare_matched_pairs(ungraded), compare_matched_pairs(graded)
    assert (ungraded_report.comparable_pairs, ungraded_report.excluded, len(ungraded_report.assignments)) == (
        graded_report.comparable_pairs, graded_report.excluded, len(graded_report.assignments),
    )
    bad = [replace(c, evidence_valid=False) for c in graded]
    assert _paired(bad).reasons == ("evidence_valid-invalid",)
    one_arm_missing = [replace(c, evidence_valid=None) if c.runner == CURSOR else c for c in graded]
    for left, right in ((CLAUDE, CURSOR), (CURSOR, CLAUDE)):
        assert _paired(one_arm_missing, left=left, right=right).reasons == ("evidence_valid-unmeasured",)
    swapped_missing = [
        replace(c, evidence_valid=None) if c.arm == "shootout" else c
        for c in _pairs(40, cursor="FAIL", swap=True, evidence_valid=True)
    ]
    assert _paired(swapped_missing).reasons == ("evidence_valid-unmeasured",)

    rows = []
    for i in range(40):
        (p_job, p_run), (s_job, s_run) = _row_pair(
            p_job_extra={"ticket_id": f"t-{i}"}, s_job_extra={"ticket_id": f"t-{i}"},
            p_run_extra={"ticket_id": f"t-{i}"}, s_run_extra={"ticket_id": f"t-{i}", "result": "FAIL"},
        )
        rows.append((p_job, p_run, s_job, s_run))
    from_rows = [
        candidate
        for p_job, p_run, s_job, s_run in rows
        for candidate in (
            candidate_from_rows(p_job, p_run, truth_result="PASS"),
            candidate_from_rows(s_job, s_run, truth_result="PASS"),
        )
    ]
    row_verdict = _paired(from_rows)
    assert (row_verdict.verdict, row_verdict.favors, row_verdict.reasons) == (
        "inconclusive", None, ("evidence_valid-unmeasured",),
    )
    graded_rows = [
        candidate
        for p_job, p_run, s_job, s_run in rows
        for candidate in (
            candidate_from_rows(p_job, p_run, truth_result="PASS", evidence_valid=True),
            candidate_from_rows(s_job, s_run, truth_result="PASS", evidence_valid=True),
        )
    ]
    graded_verdict = _paired(graded_rows)
    assert (graded_verdict.verdict, graded_verdict.favors, graded_verdict.reasons) == ("difference", CLAUDE, ())
    assert _paired(graded_rows, left=CURSOR, right=CLAUDE).favors == CLAUDE
