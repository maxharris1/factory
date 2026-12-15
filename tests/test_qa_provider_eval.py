import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from lib.redact import redact
from tests.test_dashboard import make_db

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


def cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), "export", *args], capture_output=True, text=True)


def export(path, limit=10, source="--fixture"):
    proc = cli(source, str(path), "--until", UNTIL, "--limit", str(limit), "--format", "json")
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
        lane("draw", "one"), lane("mixed", "two"), lane("mixed", "three", slice=2, runner=CURSOR),
    ]
    data = export(fixture(tmp_path, jobs=jobs, qa_runs=runs, qa_lanes=lanes))
    assert data["assigned"] == {CURSOR: 1, CLAUDE: 3}
    assert data["served"] == {CLAUDE: 1, "mixed": 1, CURSOR: 1, "unserved": 1}
    assert data["transitions"] == {CURSOR: {CLAUDE: 1}, CLAUDE: {"mixed": 1, CURSOR: 1, "unserved": 1}}
    assert [j["fallback"] for j in data["jobs"]] == [True, True, True, False]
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
        lane("late", "active", started_at=100, finished_at=101, slice=3),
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
    assert proc.returncode and not proc.stdout and "private" not in proc.stderr


@pytest.mark.parametrize("until,limit", [("1970-01-01T00:01:40", 1), ("1970-01-01T01:01:40+01:00", 1), (UNTIL, 0)])
def test_export_rejects_unfrozen_selection(tmp_path, until, limit):
    proc = cli("--fixture", str(fixture(tmp_path, jobs=[])), "--until", until, "--limit", str(limit))
    assert proc.returncode == 2 and not proc.stdout


@pytest.mark.parametrize("wal", [False, True])
def test_export_sqlite_matches_fixture_without_touching_source(tmp_path, wal):
    tables = {"jobs": [job("selected", 70)], "qa_runs": [run("selected")],
              "qa_lanes": [lane("selected", "first", runner=CURSOR)]}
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
    assert proc.returncode == 2 and not proc.stdout and "private" not in proc.stderr
