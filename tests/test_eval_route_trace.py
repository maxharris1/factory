import json
import sqlite3
from contextlib import closing

import pytest

from lib import eval_route_trace, exposure

REPO = "acme/widgets"
SIBLING = "acme/other"
SHIP = 1_000_000.0
TEMPLATE = "c" * 64
SECRET_DETAIL = "Private prompt text for operator-7"


def _job(n: int) -> str:
    return f"{n:032x}"


def _routing(**routing) -> str:
    return json.dumps({"routing": routing, "brief": SECRET_DETAIL, "host": "private-host"})


def _expose(db, n, harness, model, effort, cli="2.1.0 (Claude Code)"):
    db.execute(
        "INSERT INTO job_exposure (job_id, model, cli_version, brief_sha256, skill_paths, host, factory_revision, "
        "recorded_at, effort, harness, skills_lock_sha, brief_template_hash) "
        "VALUES (?, ?, ?, ?, '[\"/home/operator/skills\"]', 'private-host', ?, ?, ?, ?, ?, ?)",
        (_job(n), model, cli, "d" * 64, "e" * 40, SHIP - 50, effort, harness, "f" * 64, TEMPLATE),
    )


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "orch.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at);"
            "CREATE TABLE jobs (id, repo, ticket_id, action, created_at, recipient, attempt, detail);"
            "CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, bot TEXT, harness TEXT, repo TEXT);"
        )
        db.execute(exposure.DDL)
        for repo, ticket in ((REPO, "1"), (REPO, "2"), (SIBLING, "9")):
            db.execute("INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, ?, 'merged', ?)",
                       (repo, ticket, SHIP))
        jobs = (
            (1, REPO, "plan", "claude", 1,
             _routing(builder="codex", reviewer="claude", planner="claude", plan_model="claude-opus-5-5",
                      plan_effort="high")),
            (2, REPO, "build", "codex", 1,
             _routing(builder="codex", reviewer="claude", builder_model="gpt-5.5", builder_effort="medium",
                      sample={"build": {"role": "build", "harness": "cursor", "seed": "acme/widgets#1",
                                        "picked": False, "skipped_reason": "usage-held"}})),
            (3, REPO, "review", "claude", 1, _routing(builder="codex", reviewer="claude")),
            (4, REPO, "build", "codex", 2,
             json.dumps({"routing": {"builder": "codex", "reviewer": "claude"}, "retry_of": _job(2)})),
            (5, REPO, "fix", "codex", 1, None),
            (6, SIBLING, "build", "claude", 1, _routing(builder="claude", reviewer="codex")),
        )
        for n, repo, role, recipient, attempt, detail in jobs:
            ticket = "9" if repo == SIBLING else "1"
            db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (_job(n), repo, ticket, role, SHIP - 100 + n, recipient, attempt, detail))
        _expose(db, 1, "claude", "claude-opus-5-5", "high")
        _expose(db, 2, "codex", "gpt-5.5", "medium", cli="codex-cli 0.98.0")
        _expose(db, 3, "gemini", "gemini-3.8-pro", "turbo", cli="/home/operator/bin/gemini 1.0")
        _expose(db, 6, "claude", "claude-sonnet-5-5", "low")
        db.execute("INSERT INTO job_telemetry VALUES (?, 'operator-bot', 'codex', ?)", (_job(5), REPO))
    return path


def _attempts(traced):
    return {(row["role"], row["attempt"]): row for row in traced["attempts"]}


def test_trace_separates_assigned_skipped_draw_fallback_retry_and_missing_execution(snapshot):
    rows = _attempts(eval_route_trace.trace(snapshot, REPO))
    assert rows[("plan", 1)]["route"] == "assigned"
    assert rows[("plan", 1)]["requested"] == {"harness": "claude", "model": "claude-opus-5-5", "effort": "high"}
    assert rows[("plan", 1)]["executed"] == {
        "harness": "claude", "model": "claude-opus-5-5", "effort": "high",
        "cli_version": "2.1.0 (Claude Code)", "prompt_fingerprint": TEMPLATE,
    }
    build = rows[("build", 1)]
    assert (build["route"], build["retry"]) == ("assigned", False)
    assert build["draw"] == {"status": "skipped", "harness": "cursor", "skipped_reason": "usage-held"}
    assert build["requested"] == {"harness": "codex", "model": "gpt-5.5", "effort": "medium"}
    assert build["executed"]["cli_version"] == "codex-cli 0.98.0"
    review = rows[("review", 1)]
    assert (review["route"], review["requested"]["harness"], review["executed"]["harness"]) == (
        "fallback", "claude", "gemini")
    assert review["draw"]["status"] == "none"
    retry = rows[("build", 2)]
    assert (retry["route"], retry["retry"], retry["planned"]) == ("missing-execution", True, {"harness": "codex"})
    assert set(retry["executed"].values()) == {"unknown"}


def test_unknowns_stay_unknown_and_counts_cover_work_without_attempts(snapshot):
    traced = eval_route_trace.trace(snapshot, REPO)
    rows = _attempts(traced)
    assert rows[("review", 1)]["executed"]["effort"] == "unknown"
    assert rows[("review", 1)]["executed"]["cli_version"] == "unknown"
    fix = rows[("fix", 1)]
    assert (fix["route"], fix["planned"]["harness"]) == ("unknown", "codex")
    assert fix["requested"]["harness"] == fix["executed"]["harness"] == fix["draw"]["status"] == "unknown"
    assert (traced["eligible_work"], traced["work_without_attempt"]) == (2, 1)
    assert traced["counts"]["build"] == {
        "attempts": 2, "assigned": 1, "fallback": 0, "missing-execution": 1, "unknown": 0,
        "skipped_draw": 1, "retry": 1, "work_without_attempt": 1,
    }
    assert traced["counts"]["review"]["fallback"] == 1
    assert traced["counts"]["fix"] == {
        "attempts": 1, "assigned": 0, "fallback": 0, "missing-execution": 0, "unknown": 1,
        "skipped_draw": 0, "retry": 0, "work_without_attempt": 1,
    }


def test_legacy_schema_never_reports_missing_execution(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(f"""
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at);
            INSERT INTO ticket_transitions VALUES (1, '{REPO}', '1', 'merged', {SHIP});
            CREATE TABLE jobs (id, repo, ticket_id, action, created_at, recipient);
            INSERT INTO jobs VALUES ('{_job(1)}', '{REPO}', '1', 'build', {SHIP - 10}, 'claude-bot');
        """)
    [row] = eval_route_trace.trace(path, REPO)["attempts"]
    assert row["route"] == row["retry"] == row["planned"]["harness"] == row["requested"]["harness"] == "unknown"
    assert set(row["executed"].values()) == {"unknown"}


def test_repeated_export_is_stable_read_only_and_holds_one_project(snapshot, tmp_path):
    before = snapshot.read_bytes()
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    eval_route_trace.export(snapshot, first, REPO.upper())
    eval_route_trace.export(snapshot, second, REPO)
    assert first.read_bytes() == second.read_bytes()
    assert snapshot.read_bytes() == before
    assert set(tmp_path.iterdir()) == {snapshot, first, second}
    text = first.read_text()
    assert json.loads(text)["project"] == REPO
    for forbidden in (SIBLING, "claude-sonnet-5-5", "operator", "private", "/home", "seed", "acme/widgets#1",
                      "d" * 64, "e" * 40, "f" * 64, _job(1), "recipient", "detail\""):
        assert forbidden not in text


def test_export_refuses_to_overwrite_its_snapshot(snapshot):
    with pytest.raises(eval_route_trace.eval_corpus.EvalCorpusError):
        eval_route_trace.export(snapshot, snapshot, REPO)


def test_dispatcher_failover_counts_as_fallback_from_the_original_request(snapshot):
    from lib.dispatch.helpers import routing_after_failover
    from lib.role_router import Candidate

    with closing(sqlite3.connect(snapshot)) as db, db:
        [source] = db.execute("SELECT detail FROM jobs WHERE id = ?", (_job(2),)).fetchone()
        detail = routing_after_failover(json.loads(source), "build", Candidate("gemini", "gemini-pro", "medium"), _job(2))
        db.execute("DELETE FROM job_exposure WHERE job_id = ?", (_job(2),))
        db.execute("UPDATE jobs SET attempt = 1, recipient = 'gemini', detail = ? WHERE id = ?",
                   (json.dumps(detail), _job(4)))
        _expose(db, 4, "gemini", "gemini-pro", "medium")
    traced = eval_route_trace.trace(snapshot, REPO)
    replacement = _attempts(traced)[("build", 2)]
    assert replacement["route"] == "fallback"
    assert replacement["requested"]["harness"] == "codex"
    assert replacement["executed"]["harness"] == "gemini"
    assert traced["counts"]["build"]["fallback"] == 1


def test_undated_exposure_stays_unknown_like_the_cohort(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("ALTER TABLE job_exposure DROP COLUMN recorded_at")
    plan = _attempts(eval_route_trace.trace(snapshot, REPO))[("plan", 1)]
    assert set(plan["executed"].values()) == {"unknown"}
    assert plan["route"] == "unknown"


def test_unparsable_recorded_at_stays_unknown(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE job_exposure SET recorded_at = 'not-a-time' WHERE job_id = ?", (_job(1),))
    plan = _attempts(eval_route_trace.trace(snapshot, REPO))[("plan", 1)]
    assert set(plan["executed"].values()) == {"unknown"}
    assert plan["route"] == "unknown"


def test_effort_the_model_does_not_support_stays_unknown(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE job_exposure SET model = 'gemini-3.8-flash', effort = 'medium' WHERE job_id = ?",
                   (_job(3),))
        db.execute("UPDATE job_exposure SET harness = 'cursor', effort = 'high' WHERE job_id = ?", (_job(1),))
        db.execute("UPDATE jobs SET detail = ? WHERE id = ?",
                   (_routing(builder="codex", reviewer="gemini", reviewer_model="gemini-3.8-flash",
                             reviewer_effort="low"), _job(3)))
    rows = _attempts(eval_route_trace.trace(snapshot, REPO))
    assert rows[("review", 1)]["executed"]["effort"] == "unknown"
    assert rows[("review", 1)]["requested"]["effort"] == "unknown"
    assert rows[("plan", 1)]["executed"]["effort"] == "unknown"


@pytest.mark.parametrize("banner", [
    "codex-cli 0.98.0 (private-host operator-7)",
    "operator-7 1.2.3",
    "1.2.3 (operator-7)",
    "1.2.3-operator7",
])
def test_cli_version_with_identifiers_is_unknown(snapshot, tmp_path, banner):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE job_exposure SET cli_version = ? WHERE job_id = ?", (banner, _job(2)))
    out = tmp_path / "trace.json"
    eval_route_trace.export(snapshot, out, REPO)
    assert "operator" not in out.read_text() and "private" not in out.read_text()
    assert _attempts(json.loads(out.read_text()))[("build", 1)]["executed"]["cli_version"] == "unknown"


@pytest.mark.parametrize("banner", ["2.1.0 (Claude Code)", "codex-cli 0.98.0", "0.12.1", "1.0.0-beta.2"])
def test_recognized_cli_versions_survive(snapshot, banner):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE job_exposure SET cli_version = ? WHERE job_id = ?", (banner, _job(2)))
    assert _attempts(eval_route_trace.trace(snapshot, REPO))[("build", 1)]["executed"]["cli_version"] == banner


def test_failover_source_from_another_project_stays_unknown(snapshot):
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("UPDATE jobs SET detail = ? WHERE id = ?",
                   (json.dumps({"routing": {"builder": "gemini"}, "failover_of": _job(6)}), _job(4)))
    replacement = _attempts(eval_route_trace.trace(snapshot, REPO))[("build", 2)]
    assert replacement["requested"]["harness"] == "unknown"
