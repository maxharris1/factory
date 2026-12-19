import json
import sqlite3
from contextlib import closing

import pytest

from lib import eval_route_trace, exposure, job_detail
from lib.role_router import (
    BuildShare, Candidate, GuardFacts, ReviewShare, Sample, ShareTable, TicketFacts, draw, parse_sample, sample_json,
)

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
    assert build["draw"] == {"status": "unclassified", "harness": "unknown", "skipped_reason": None}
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
        "skipped_draw": 0, "missed_draw": 0, "unclassified_draw": 1, "retry": 1, "work_without_attempt": 1,
    }
    assert traced["counts"]["review"]["fallback"] == 1
    assert traced["counts"]["fix"] == {
        "attempts": 1, "assigned": 0, "fallback": 0, "missing-execution": 0, "unknown": 1,
        "skipped_draw": 0, "missed_draw": 0, "unclassified_draw": 0, "retry": 0, "work_without_attempt": 1,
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


_HELD = {"codex": GuardFacts(usage_held=True), "gemini": GuardFacts(usage_held=True)}
_CONTROL_POOL = (Candidate("codex", "gpt-6.2-astra"), Candidate("claude", "claude-opus-5-5"),
                 Candidate("cursor", "grok-4.7"), Candidate("gemini", "gemini-4-neon"))
_CONTROL_RUNS = ((0.65, 0.35, 0.0, 0.0), (0.55, 0.35, 0.10, 0.0), (0.65, 0.25, 0.10, 0.0))


def _review_shares(codex: float, claude: float, gemini: float, cursor: float) -> tuple[ReviewShare, ...]:
    return (ReviewShare("codex", codex), ReviewShare("claude", claude),
            ReviewShare("cursor", cursor), ReviewShare("gemini", gemini))


def _control_sample(codex: float, claude: float, gemini: float, cursor: float) -> dict:
    table = ShareTable(review=_review_shares(codex, claude, gemini, cursor), version=1)
    drawn = draw("review", TicketFacts(repo="MaxHarris1/Factory", ticket=73, risk="high", plan_first=False), table, _CONTROL_POOL, _HELD,
                 shares={}, builder_family="anthropic")
    return sample_json(Sample(review=drawn))


def _control_snapshot(path, samples, executed=("cursor", "cursor", "codex"), extra=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at);"
            "CREATE TABLE jobs (id, repo, ticket_id, action, created_at, recipient, attempt, detail);"
        )
        db.execute(exposure.DDL)
        rows = [(n, str(n), 1, {"sample": sample}) for n, sample in enumerate(samples, 1)]
        for n, ticket, attempt, extra_detail in (*rows, *extra):
            routing = {"builder": "claude", "builder_model": "claude-opus-5-5", "reviewer": "cursor",
                       **{k: v for k, v in extra_detail.items() if k != "retry_of"}}
            detail = {"routing": routing, "brief": SECRET_DETAIL, "host": "private-host"}
            if "retry_of" in extra_detail:
                detail["retry_of"] = extra_detail["retry_of"]
            db.execute("INSERT OR IGNORE INTO ticket_transitions (repo, ticket_id, to_state, at) "
                       "SELECT ?, ?, 'merged', ? WHERE NOT EXISTS "
                       "(SELECT 1 FROM ticket_transitions WHERE ticket_id = ?)", (REPO, ticket, SHIP, ticket))
            db.execute("INSERT INTO jobs VALUES (?, ?, ?, 'review', ?, 'cursor', ?, ?)",
                       (_job(n), REPO, ticket, SHIP - 100 + n, attempt, json.dumps(detail)))
        for n, harness in enumerate(executed, 1):
            _expose(db, n, harness, {"cursor": "grok-4.7", "codex": "gpt-6.2-astra"}[harness], "medium")
    return path


def test_export_credits_only_the_landed_gemini_draw_as_skipped_for_usage(tmp_path):
    snapshot = _control_snapshot(tmp_path / "orch.db", [_control_sample(*shares) for shares in _CONTROL_RUNS])
    before = snapshot.read_bytes()
    out = tmp_path / "trace.json"
    eval_route_trace.export(snapshot, out, REPO)
    assert snapshot.read_bytes() == before
    traced = json.loads(out.read_text())
    rows = [row for row in traced["attempts"] if row["role"] == "review"]
    assert [row["draw"] for row in rows] == [
        {"status": "missed", "harness": None, "skipped_reason": None},
        {"status": "missed", "harness": None, "skipped_reason": None},
        {"status": "skipped", "harness": "gemini", "skipped_reason": "usage-held"},
    ]
    assert [(row["requested"]["harness"], row["executed"]["harness"], row["route"]) for row in rows] == [
        ("cursor", "cursor", "assigned"), ("cursor", "cursor", "assigned"), ("cursor", "codex", "fallback"),
    ]
    counts = traced["counts"]["review"]
    assert (counts["skipped_draw"], counts["missed_draw"], counts["unclassified_draw"]) == (1, 2, 0)


def _old(sample: dict) -> dict:
    return {"review": {k: v for k, v in sample["review"].items() if k != "landed"}}


def test_old_samples_with_a_guard_reason_stay_unclassified(tmp_path, monkeypatch):
    from lib import role_router, routing_settings

    samples = [_old(_control_sample(*shares)) for shares in _CONTROL_RUNS]
    assert samples[2]["review"]["draw"] < 0.75 and samples[2]["review"]["skipped_reason"] == "usage-held"

    def refuse(*args, **kwargs):
        raise AssertionError("eligibility must come from the stored sample")

    for name in ("live_override", "live_routing", "live_table", "mix"):
        monkeypatch.setattr(routing_settings, name, refuse)
    for name in ("central_routing", "load_routing_yml", "draw", "review_chances"):
        monkeypatch.setattr(role_router, name, refuse)
    traced = eval_route_trace.trace(_control_snapshot(tmp_path / "orch.db", samples), REPO)
    assert [row["draw"] for row in traced["attempts"]] == [
        {"status": "unclassified", "harness": "unknown", "skipped_reason": None},
    ] * 3
    counts = traced["counts"]["review"]
    assert (counts["skipped_draw"], counts["missed_draw"], counts["unclassified_draw"]) == (0, 0, 3)


def _entry(**fields) -> dict:
    return {"sample": {"review": {"harness": "gemini", **fields}}}


@pytest.mark.parametrize(
    ("routing", "status", "harness"),
    [
        (None, "unknown", "unknown"),
        ({"reviewer": "cursor"}, "none", "unknown"),
        ({"sample": "not-a-dict"}, "none", "unknown"),
        (_entry(picked=True), "picked", "gemini"),
        (_entry(picked=True, landed=True), "picked", "gemini"),
        (_entry(picked=False, skipped_reason=None), "missed", None),
        (_entry(picked=False, skipped_reason=None, landed=False), "missed", None),
        (_entry(picked=False, skipped_reason="same-family", landed=False), "missed", None),
        (_entry(picked=False, skipped_reason="same-family", landed=True), "skipped", "gemini"),
        (_entry(picked=False, skipped_reason="refused"), "unclassified", "unknown"),
        (_entry(picked=True, landed=False), "unknown", "unknown"),
        (_entry(picked=False, skipped_reason=None, landed=True), "unknown", "unknown"),
        (_entry(picked=False, skipped_reason="usage-held", landed="yes"), "unknown", "unknown"),
        (_entry(picked=False, skipped_reason="bored", landed=True), "unknown", "unknown"),
        (_entry(picked="no"), "unknown", "unknown"),
        (_entry(picked=1), "unknown", "unknown"),
        (_entry(picked=False, skipped_reason="usage-held", landed=1), "unknown", "unknown"),
        (_entry(picked=True, harness="private-host"), "picked", "unknown"),
    ],
)
def test_missing_malformed_and_contradictory_draws(routing, status, harness):
    drawn = eval_route_trace._draw("review", routing)
    assert (drawn["status"], drawn["harness"]) == (status, harness)
    assert (drawn["skipped_reason"] is None) == (status != "skipped")


def test_a_retry_reads_the_same_draw_status_as_its_first_attempt(tmp_path):
    samples = [_control_sample(*shares) for shares in _CONTROL_RUNS]
    retries = [
        (3 + n, str(n), 2, {"sample": sample_json(parse_sample(sample)), "retry_of": _job(n)})
        for n, sample in enumerate(samples, 1)
    ]
    traced = eval_route_trace.trace(_control_snapshot(tmp_path / "orch.db", samples, extra=retries), REPO)
    rows = {(row["ticket_id"], row["attempt"]): row for row in traced["attempts"]}
    for ticket in ("1", "2", "3"):
        first, retry = rows[(ticket, 1)], rows[(ticket, 2)]
        assert retry["retry"] is True
        assert retry["draw"] == first["draw"]
    counts = traced["counts"]["review"]
    assert (counts["skipped_draw"], counts["missed_draw"], counts["retry"]) == (2, 4, 3)


def test_export_is_byte_stable_and_redacted(tmp_path):
    samples = [_control_sample(*shares) for shares in _CONTROL_RUNS]
    samples[0]["review"].update(harness="private-host", picked=True, landed=True, skipped_reason=None)
    snapshot = _control_snapshot(tmp_path / "orch.db", samples)
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    eval_route_trace.export(snapshot, first, REPO)
    eval_route_trace.export(snapshot, second, REPO)
    assert first.read_bytes() == second.read_bytes()
    text = first.read_text()
    for forbidden in (SECRET_DETAIL, "private-host", "/home/operator", "seed", "#73", "landed"):
        assert forbidden not in text
    assert json.loads(text)["attempts"][0]["draw"] == {"status": "picked", "harness": "unknown", "skipped_reason": None}


def test_a_cold_spilled_route_reads_back_from_its_sidecar_for_a_review_and_its_retry(tmp_path):
    ticket = TicketFacts(repo="example-org/" + "r" * 98, ticket=6899, risk="high", plan_first=False)
    table = ShareTable(build=(BuildShare("claude", 1.0),), review=_review_shares(1.0, 0.0, 0.0, 0.0), version=1)
    builders = (Candidate("claude", "claude-opus-5-5"),)
    build = draw("build", ticket, table, builders, {}, shares={})
    review = draw("review", ticket, table, _CONTROL_POOL, {}, shares={}, build=build, build_pool=builders,
                  builder_family="anthropic")
    sample = sample_json(Sample(build=build, review=review))
    retry = (2, "1", 2, {"sample": sample_json(parse_sample(sample)), "retry_of": _job(1)})
    snapshot = _control_snapshot(tmp_path / "orch.db", [sample], executed=("codex", "codex"), extra=[retry])
    route = {"reviewer": "codex", "reviewer_model": "gpt-6.2-astra", "reviewer_effort": "medium",
             "builder_effort": "high", "writers": [{"harness": "claude", "model": "claude-opus-5-5"}] * 3}
    with closing(sqlite3.connect(snapshot)) as db:
        for job, raw in db.execute("SELECT id, detail FROM jobs").fetchall():
            detail = json.loads(raw)
            detail["routing"].update(route)
            db.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job))
        db.commit()
    before = eval_route_trace.trace(snapshot, REPO)["attempts"]
    with closing(sqlite3.connect(snapshot)) as db:
        db.executescript(
            "ALTER TABLE jobs ADD COLUMN state DEFAULT 'done';"
            "ALTER TABLE jobs ADD COLUMN failure_handled DEFAULT 0;"
            "CREATE TABLE ticket_state (repo, ticket_id, workflow_state);"
        )
        db.execute("INSERT INTO ticket_state VALUES (?, '1', 'merged')", (REPO,))
        db.commit()
        stored = [json.loads(raw) for (raw,) in db.execute("SELECT detail FROM jobs")]
        assert all(dict(job_detail._key_sizes(d))["routing"] > job_detail.INLINE_LIMIT for d in stored)
        assert job_detail.spill_cold(db) == 2
        assert all("routing" not in json.loads(raw) for (raw,) in db.execute("SELECT detail FROM jobs"))
    out = tmp_path / "trace.json"
    eval_route_trace.export(snapshot, out, REPO)
    after = json.loads(out.read_text())["attempts"]
    assert after == before
    assert [(row["attempt"], row["retry"], row["draw"]["status"], row["route"]) for row in after] == [
        (1, False, "picked", "assigned"), (2, True, "picked", "assigned"),
    ]
    requested = {"harness": "codex", "model": "gpt-6.2-astra", "effort": "medium"}
    assert [row["requested"] for row in after] == [requested] * 2
    (tmp_path / job_detail.DIRECTORY / f"{_job(1)}.json").unlink()
    lost = eval_route_trace.trace(snapshot, REPO)["attempts"]
    assert [(row["requested"]["harness"], row["route"]) for row in lost] == [
        ("unknown", "unknown"), ("codex", "assigned"),
    ]
