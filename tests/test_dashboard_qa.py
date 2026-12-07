from __future__ import annotations

import copy
import json
import re
import sqlite3
from pathlib import Path

import pytest

from lib import telemetry
from lib.dashboard import QA_LANE_WINDOW, RECENT_QA_LANES, _qa_agent_url, collect_snapshot, render_pages
from lib.orch_yml import OrchConfig, QaWorkerConfig
from tests import dashboard_test_support as layout
from tests.test_dashboard import NOW, add_job, add_ticket, make_db
from tests.dashboard_test_support import (
    BAR,
    CHART,
    _board_script as _script,
    _board_server as _server,
    _card,
    _dom_text as _text,
    _no_script,
    _run_page,
    _section,
)

REPO = "maxharris1/factory"
RUNNING = ("500", "run-500")
REPORTED = ("501", "0123456789abcdef" * 2)
SHOOTOUT = ("501", "fedcba9876543210" * 2)
NO_QA = "502"
CAP = 2
EVIDENCE_ROOT = "/srv/qa-evidence-private"
REPORT_COMMENT, SHOOTOUT_COMMENT = "9001", "9002"


def _run(connection, run_id: str, ticket_id: str, *, repo: str = REPO, head: str = "h2", scope: str = "full",
         runner: str = "claude-cloud", arm: str = "primary", state: str = "reported", result: str | None = None,
         reason: str | None = None, started_at: float = NOW - 900, finished_at: float | None = None,
         evidence_dir: str | None = None, bucket_deleted_at: float | None = None,
         comment_id: str | None = None) -> None:
    connection.execute(
        "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
        "reason, started_at, finished_at, evidence_dir, bucket_deleted_at, comment_id) "
        "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, repo, ticket_id, head, scope, runner, arm, None if scope == "none" else f"j-{run_id[:8]}",
         state, result, reason, started_at, finished_at, evidence_dir, bucket_deleted_at, comment_id),
    )


AGENT_URL = "https://agent.example.invalid/a"


def _lane(connection, run_id: str, slice_: int, asked: list[str], *, kind: str = "head", attempt: int = 1,
          state: str = "reported", runner: str = "claude-cloud", results: dict[str, str] | None = None,
          lane_id: str | None = None, agent_url: str | None = AGENT_URL, started_at: float = NOW - 600,
          finished_at: float | None = None) -> None:
    result = None if results is None else json.dumps(
        {"scenarios": [{"id": "s-" + item.removeprefix("qa-"), "result": word} for item, word in results.items()]}
    )
    connection.execute(
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
        "runner, agent_url, state, attempt, result, started_at, finished_at) "
        "VALUES (?, ?, 'j', ?, ?, 1, ?, 'c', 'b', ?, ?, ?, ?, ?, ?, ?)",
        (lane_id or f"{run_id}-{slice_}-{attempt}", run_id, slice_, kind, json.dumps(asked), runner, agent_url,
         state, attempt, result, started_at, finished_at),
    )


def qa_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        for ticket_id, state in ((RUNNING[0], "ship"), (REPORTED[0], "ship"), (NO_QA, "review")):
            add_ticket(connection, REPO, ticket_id, state=state)
        _run(connection, RUNNING[1], RUNNING[0], repo=REPO.upper(), state="running", started_at=NOW - 125,
             comment_id="12ab")
        _lane(connection, RUNNING[1], 0, ["qa-1"], state="running")
        _lane(connection, RUNNING[1], 1, ["qa-2"], state="launching")

        _run(connection, "a" * 32, REPORTED[0], head="h1", result="PASS", finished_at=NOW - 2000)
        _run(connection, SHOOTOUT[1], SHOOTOUT[0], runner="cursor-cloud", arm="shootout", result="FAIL",
             finished_at=NOW - 400, evidence_dir=f"{EVIDENCE_ROOT}/{SHOOTOUT[1]}", bucket_deleted_at=NOW - 100,
             comment_id=SHOOTOUT_COMMENT)
        _lane(connection, SHOOTOUT[1], 0, ["qa-1"], runner="cursor-cloud", results={"qa-1": "failed"})
        _run(connection, REPORTED[1], REPORTED[0], result="PASS", finished_at=NOW - 300,
             evidence_dir=f"{EVIDENCE_ROOT}/{REPORTED[1]}", comment_id=REPORT_COMMENT)
        _lane(connection, REPORTED[1], 0, ["qa-1", "qa-2"], results={"qa-1": "verified", "qa-2": "failed"})
        _lane(connection, REPORTED[1], 1, ["qa-3", "qa-4"], state="gap")
        _lane(connection, REPORTED[1], 1, ["qa-3", "qa-4"], attempt=2,
              results={"qa-3": "verified", "qa-4": "verified"})
        _lane(connection, REPORTED[1], 2, ["qa-2"], kind="base-check", results={"qa-2": "verified"})

        _run(connection, "b" * 32, NO_QA, scope="none", state="reported", result="PASS", finished_at=NOW - 10)
        _run(connection, "c" * 32, NO_QA, state="cancelled")
        _run(connection, "d" * 32, "999", state="running")

        for job_id, repo, ticket_id in (("j-qa-1", "maxharris1/cleffy", "12"), ("j-qa-2", "maxharris1/cleffy", "13"),
                                        ("j-qa-3", REPO, "503")):
            add_job(connection, job_id, action="qa", recipient="qa", repo=repo, ticket_id=ticket_id)
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    orch = OrchConfig(poll_seconds=30, projects=(), qa=QaWorkerConfig(max_cloud_lanes=CAP))
    return collect_snapshot(db, log, now=NOW, chart_path=CHART, orch=orch)


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory) -> dict:
    return qa_snapshot(tmp_path_factory.mktemp("qa"))


def test_the_snapshot_carries_each_tracked_tickets_runs_at_its_newest_head(snapshot: dict) -> None:
    assert snapshot["qa"]["runs"] == [
        {"repo": REPO.upper(), "ticket_id": RUNNING[0], "runner": "claude-cloud", "arm": "primary",
         "state": "running", "scope": "full", "result": None, "lanes": 2, "passed": None, "total": None,
         "elapsed_seconds": 125, "run": None, "evidence": "none", "evidence_label": "no evidence", "comment": None,
         "pr": None, "scenarios": [], "media": []},
        {"repo": REPO, "ticket_id": REPORTED[0], "runner": "claude-cloud", "arm": "primary",
         "state": "reported", "scope": "full", "result": "PASS", "lanes": 2, "passed": 3, "total": 4,
         "elapsed_seconds": 600, "run": [REPORTED[1][:16], REPORTED[1][16:]], "evidence": "present",
         "evidence_label": None, "comment": REPORT_COMMENT, "pr": None,
         "scenarios": [
             {"id": "qa-1", "result": "verified"},
             {"id": "qa-2", "result": "failed"},
             {"id": "qa-3", "result": "verified"},
             {"id": "qa-4", "result": "verified"},
         ],
         "media": []},
        {"repo": REPO, "ticket_id": SHOOTOUT[0], "runner": "cursor-cloud", "arm": "shootout",
         "state": "reported", "scope": "full", "result": "FAIL", "lanes": 1, "passed": 0, "total": 1,
         "elapsed_seconds": 500, "run": [SHOOTOUT[1][:16], SHOOTOUT[1][16:]], "evidence": "pruned",
         "evidence_label": "evidence pruned", "comment": SHOOTOUT_COMMENT, "pr": None,
         "scenarios": [{"id": "qa-1", "result": "failed"}],
         "media": []},
    ]
    assert snapshot["qa"]["cap"] == CAP
    assert snapshot["qa"]["runners"] == [
        {"runner": "claude-cloud", "open": 2},
        {"runner": "cursor-cloud", "open": 0},
        {"runner": "local-docker", "open": 0},
    ]
    assert snapshot["qa"]["queued"] == [{"repo": "maxharris1/cleffy", "count": 2}, {"repo": REPO, "count": 1}]
    assert [(lane["state"], lane["agent_url"]) for lane in snapshot["qa"]["lanes"]] == [
        ("running", AGENT_URL), ("launching", AGENT_URL),
    ]
    shown = json.dumps(snapshot)
    for private in (REPORTED[1], SHOOTOUT[1], EVIDENCE_ROOT, "evidence_dir", "bucket_deleted_at"):
        assert private not in shown


def test_a_database_without_the_evidence_columns_reads_as_no_evidence(tmp_path: Path) -> None:
    def build(connection) -> None:
        connection.execute("ALTER TABLE qa_runs DROP COLUMN evidence_dir")
        connection.execute("ALTER TABLE qa_runs DROP COLUMN bucket_deleted_at")
        _legacy_run(connection, "e" * 32, RUNNING[0])

    [run] = _one_ticket(tmp_path, build)["qa"]["runs"]
    assert (run["evidence"], run["evidence_label"], run["comment"]) == ("none", "no evidence", "77")


def _legacy_run(connection, run_id: str, ticket_id: str) -> None:
    connection.execute(
        "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
        "comment_id, started_at, finished_at) "
        "VALUES (?, ?, ?, 'h2', 1, 'full', 'claude-cloud', 'primary', 'j-1', 'reported', 'PASS', '77', ?, ?)",
        (run_id, REPO, ticket_id, NOW - 900, NOW - 300),
    )


def test_a_database_without_qa_tables_reads_as_no_qa(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    sqlite3.connect(db).close()
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    assert collect_snapshot(db, log, now=NOW)["qa"] == {
        "runs": [],
        "cap": None,
        "runners": [
            {"runner": "claude-cloud", "open": 0},
            {"runner": "cursor-cloud", "open": 0},
            {"runner": "local-docker", "open": 0},
        ],
        "queued": [],
        "lanes": [],
    }


def _qa_lines(card: dict) -> list[str]:
    return [_text(line) for line in card["kids"][-1]["kids"] if "tk-run" in line["attrs"].get("class", "")
            and _text(line).startswith("QA")]


def _marks(card: dict) -> list[list[tuple[str, str, str | None]]]:
    return [
        [(kid["tag"], _text(kid), kid["attrs"].get("href")) for kid in line["kids"]
         if isinstance(kid, dict) and (kid["tag"] == "a" or "class" not in kid["attrs"])]
        for line in card["kids"][-1]["kids"]
        if "tk-run" in line["attrs"].get("class", "") and _text(line).startswith("QA")
    ]


def _comment_href(number: str, comment: str) -> str:
    return f"https://github.com/{REPO}/issues/{number}#issuecomment-{comment}"


def _links(card: dict) -> list[str]:
    found = []

    def walk(node: dict) -> None:
        for kid in node["kids"]:
            if isinstance(kid, dict):
                if kid["tag"] == "a" and kid["attrs"]["href"].startswith("/qa/"):
                    found.append(kid["attrs"]["href"])
                walk(kid)

    walk(card)
    return found


def test_ac1_a_running_run_shows_runner_state_scope_lanes_and_elapsed(snapshot: dict) -> None:
    card = _card(_server(snapshot)["pipeline"], f"{REPO}#{RUNNING[0]}")
    assert _qa_lines(card) == ["QAclaude-cloudrunning · full · 2 lanesno evidence2m 05s"]
    assert _marks(card) == [[("span", "no evidence", None)]]
    assert _links(card) == []


def test_ac1_ac2_a_reported_head_shows_scenarios_evidence_and_primary_before_shootout(snapshot: dict) -> None:
    card = _card(_server(snapshot)["pipeline"], f"{REPO}#{REPORTED[0]}")
    assert _qa_lines(card) == [
        "QA PASSclaude-cloudreported · full · 2 lanes · 3/4 scenariosevidenceQA comment10m 00s",
        "QA FAILcursor-cloudshootoutreported · full · 1 lane · 0/1 scenariosevidence prunedQA comment8m 20s",
    ]
    assert _marks(card) == [
        [("a", "evidence", f"/qa/runs/{REPORTED[1]}"), ("a", "QA comment", _comment_href(REPORTED[0], REPORT_COMMENT))],
        [("span", "evidence pruned", None), ("a", "QA comment", _comment_href(REPORTED[0], SHOOTOUT_COMMENT))],
    ]
    assert _links(card) == [f"/qa/runs/{REPORTED[1]}"]


def _with_ticket_refs(snapshot: dict, ticket_id: str, **refs) -> dict:
    changed = copy.deepcopy(snapshot)
    for row in changed["tickets"]:
        if row["ticket_id"] == ticket_id:
            row.update(refs)
    return changed


def test_the_qa_comment_falls_back_to_the_source_issue_and_needs_github_refs(snapshot: dict) -> None:
    key = f"{REPO}#{REPORTED[0]}"
    issue = _card(_server(_with_ticket_refs(snapshot, REPORTED[0], pr=None, source="#77"))["pipeline"], key)
    assert [marks[-1] for marks in _marks(issue)] == [
        ("a", "QA comment", _comment_href("77", REPORT_COMMENT)),
        ("a", "QA comment", _comment_href("77", SHOOTOUT_COMMENT)),
    ]
    bare = _card(_server(_with_ticket_refs(snapshot, REPORTED[0], pr=None, source=None))["pipeline"], key)
    assert _marks(bare) == [[("a", "evidence", f"/qa/runs/{REPORTED[1]}")], [("span", "evidence pruned", None)]]


def _malformed(snapshot: dict) -> dict:
    changed = copy.deepcopy(snapshot)
    base = next(run for run in changed["qa"]["runs"] if run["ticket_id"] == REPORTED[0])
    halves = [
        [REPORTED[1][:16], REPORTED[1][16:]],
        None,
        [REPORTED[1]],
        [REPORTED[1][:15], REPORTED[1][15:]],
        [REPORTED[1][:16].upper(), REPORTED[1][16:]],
        ["0123456789abcdeg", REPORTED[1][16:]],
        [1234567890123456, 1234567890123456],
        [REPORTED[1][:16], REPORTED[1][16:], ""],
    ]
    changed["qa"]["runs"] = [
        run for run in changed["qa"]["runs"] if run["ticket_id"] != REPORTED[0]
    ] + [{**base, "run": run, "comment": "7x" if run is None else None} for run in halves]
    return changed


def test_a_present_run_links_only_when_its_halves_are_two_lowercase_hex_strings(snapshot: dict) -> None:
    card = _card(_server(_malformed(snapshot))["pipeline"], f"{REPO}#{REPORTED[0]}")
    assert _marks(card) == [[("a", "evidence", f"/qa/runs/{REPORTED[1]}")]] + [[("span", "", None)]] * 7


def test_ac1_the_chip_tone_follows_state_and_result(snapshot: dict) -> None:
    pipeline = _server(snapshot)["pipeline"]
    tones = re.findall(r'<span class="chip (\w+)">(QA[^<]*)</span>', pipeline)
    assert tones == [("accent", "QA"), ("ok", "QA PASS"), ("bad", "QA FAIL")]


def test_ac4_a_card_with_no_run_is_byte_identical_to_one_without_qa(snapshot: dict) -> None:
    bare = copy.deepcopy(snapshot)
    del bare["qa"]
    with_qa, without = _server(snapshot)["pipeline"], _server(bare)["pipeline"]
    key = f'data-ticket="{REPO}#{NO_QA}"'

    def card(markup: str) -> str:
        start = markup.index(key)
        return markup[start:markup.index("</div></div>", start)]

    assert card(with_qa) == card(without)
    assert "QA" not in card(with_qa)
    assert render_pages({**bare, "qa": {"runs": [], "cap": None, "runners": [], "queued": []}})["job.html"] == (
        render_pages(bare)["job.html"]
    )


@layout.needs_node
def test_the_script_draws_the_qa_lines_like_the_server(tmp_path: Path, snapshot: dict) -> None:
    out = _script(tmp_path / "board", snapshot)
    server = _server(snapshot)
    assert out["html"]["pipeline"] == server["pipeline"]
    assert f'<a href="/qa/runs/{REPORTED[1]}">evidence</a>' in out["html"]["pipeline"]
    assert f'href="/qa/runs/{SHOOTOUT[1]}"' not in out["html"]["pipeline"]
    assert "<span>evidence pruned</span>" in out["html"]["pipeline"]
    assert "<span>no evidence</span>" in out["html"]["pipeline"]
    assert (
        f'<a href="{_comment_href(REPORTED[0], REPORT_COMMENT)}" rel="noopener noreferrer" target="_blank">'
        "QA comment</a>"
    ) in out["html"]["pipeline"]
    malformed = _malformed(snapshot)
    assert _script(tmp_path / "malformed", malformed)["html"]["pipeline"] == _server(malformed)["pipeline"]


def _qa_lane(lanes: str) -> str:
    start = lanes.index('<div class="lane" data-device="qa">')
    return lanes[start:re.compile(r'<div class="lane[" ]').search(lanes, start + 1).start()]


def test_ac3_the_lanes_page_shows_open_lanes_against_the_cap_and_queued_qa_jobs(snapshot: dict) -> None:
    lane = _qa_lane(_section(_no_script(render_pages(snapshot)["index.html"]), "lanes"))
    items = re.findall(r"<li>(.*?)</li>", lane)
    text = [re.sub(r"<[^>]+>", " ", item).split() for item in items]
    assert text == [
        ["claude-cloud", "2", "/", "2", "lanes", "at", "cap"],
        ["cursor-cloud", "0", "/", "2", "lanes"],
        ["local-docker", "0", "/", "2", "lanes"],
        ["maxharris1/cleffy", "2", "waiting"],
        [REPO, "1", "waiting"],
    ]
    assert '<div class="sub">3 waiting</div>' in lane


def test_ac3_without_a_cap_the_lane_shows_a_question_mark(snapshot: dict) -> None:
    capless = {**snapshot, "qa": {**snapshot["qa"], "cap": None}}
    lane = _qa_lane(_section(_no_script(render_pages(capless)["index.html"]), "lanes"))
    assert "2 / ? lanes" in lane and "at cap" not in lane


def test_ac3_the_qa_lane_is_left_out_when_nothing_is_open_or_queued(snapshot: dict) -> None:
    quiet = {**snapshot, "qa": {**snapshot["qa"], "queued": [],
                                "runners": [{"runner": "claude-cloud", "open": 0}, {"runner": "cursor-cloud", "open": 0}]}}
    assert 'data-device="qa"' not in render_pages(quiet)["index.html"]


@layout.needs_node
def test_ac3_the_script_draws_the_qa_lane_like_the_server(tmp_path: Path, snapshot: dict) -> None:
    server = _qa_lane(_section(_no_script(render_pages(snapshot)["index.html"]), "lanes"))
    script = _run_page(tmp_path / "busy", snapshot, "main", BAR + ["hud", "lanes"])["html"]["lanes"]
    assert _qa_lane(script) == server
    quiet = {**snapshot, "qa": {**snapshot["qa"], "queued": [],
                                "runners": [{"runner": "claude-cloud", "open": 0}, {"runner": "cursor-cloud", "open": 0}]}}
    bare = _run_page(tmp_path / "quiet", quiet, "main", BAR + ["hud", "lanes"])["html"]["lanes"]
    assert 'data-device="qa"' not in bare


def _one_ticket(tmp_path: Path, build) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, RUNNING[0], state="ship")
        build(connection)
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


def test_ac1_scenarios_count_only_the_head_slices_and_lanes_count_every_launched_slice(tmp_path: Path) -> None:
    run_id = "e" * 32

    def build(connection) -> None:
        _run(connection, run_id, RUNNING[0], result="PASS", finished_at=NOW - 300)
        _lane(connection, run_id, 0, ["qa-1"], results={"qa-1": "verified"})
        _lane(connection, run_id, 1, ["qa-2"], results={"qa-2": "verified"})
        _lane(connection, run_id, 2, ["qa-2"], kind="regression", results={"qa-2": "failed"})

    snapshot = _one_ticket(tmp_path, build)
    [run] = snapshot["qa"]["runs"]
    assert (run["lanes"], run["passed"], run["total"]) == (3, 2, 2)
    card = _card(_server(snapshot)["pipeline"], f"{REPO}#{RUNNING[0]}")
    assert _qa_lines(card) == ["QA PASSclaude-cloudreported · full · 3 lanes · 2/2 scenariosno evidence10m 00s"]
    assert _marks(card) == [[("span", "no evidence", None)]]


def test_a_partial_run_shows_partial_not_other(tmp_path: Path) -> None:
    run_id = "e" * 32

    def build(connection) -> None:
        _run(connection, run_id, RUNNING[0], result="PARTIAL", finished_at=NOW - 300)
        _lane(connection, run_id, 0, ["qa-1", "qa-2"], results={"qa-1": "verified", "qa-2": "needs-human"})

    [run] = _one_ticket(tmp_path, build)["qa"]["runs"]
    assert (run["result"], run["passed"], run["total"]) == ("PARTIAL", 1, 2)


@pytest.mark.parametrize("state", ["gap", "timed-out"])
def test_incomplete_handover_does_not_count_unverified_receipts_as_passed(tmp_path: Path, state: str) -> None:
    run_id = "e" * 32

    def build(connection) -> None:
        _run(connection, run_id, RUNNING[0], result="BLOCKED", finished_at=NOW - 300)
        _lane(connection, run_id, 0, ["qa-1"], results={"qa-1": "verified"})
        _lane(connection, run_id, 1, ["qa-2"], state=state, results={"qa-2": "verified"})

    [run] = _one_ticket(tmp_path, build)["qa"]["runs"]
    assert (run["result"], run["passed"], run["total"]) == ("BLOCKED", 1, 2)


@pytest.mark.parametrize("newer", [
    {"scope": "targeted", "state": "cancelled"},
    {"scope": "targeted", "state": "stale"},
    {"scope": "none", "state": "reported", "result": "PASS", "finished_at": NOW - 10},
    {"scope": "none", "state": "reported", "result": None, "reason": "qa-no-scenarios", "finished_at": NOW - 10},
])
def test_a_hidden_run_at_the_newest_head_never_brings_back_an_older_heads_result(tmp_path: Path, newer: dict) -> None:
    def build(connection) -> None:
        _run(connection, "a" * 32, RUNNING[0], head="ha", result="PASS", finished_at=NOW - 2000)
        _lane(connection, "a" * 32, 0, ["qa-1"], results={"qa-1": "verified"})
        _run(connection, "b" * 32, RUNNING[0], head="hb", **newer)

    snapshot = _one_ticket(tmp_path, build)
    assert snapshot["qa"]["runs"] == []
    card = _card(_server(snapshot)["pipeline"], f"{REPO}#{RUNNING[0]}")
    assert _qa_lines(card) == []
    assert _links(card) == []


@layout.needs_node
def test_qa_no_scenarios_renders_clean_card_and_classifies_rejected_rerun(tmp_path: Path) -> None:
    def build(connection) -> None:
        _run(
            connection,
            "f" * 32,
            RUNNING[0],
            scope="none",
            state="reported",
            result=None,
            reason="qa-no-scenarios",
            finished_at=NOW - 10,
        )
        connection.execute(
            "INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
            (REPO, RUNNING[0], "c-qa-no-scen", "rejected-qa-no-scenarios"),
        )

    snapshot = _one_ticket(tmp_path, build)
    assert snapshot["qa"]["runs"] == []
    assert [
        (row["outcome"], row["kind"]) for row in snapshot["poller"]["verdicts"]
    ] == [("rejected-qa-no-scenarios", "rejected")]

    bare = copy.deepcopy(snapshot)
    del bare["qa"]
    assert render_pages(snapshot)["job.html"] == render_pages(bare)["job.html"]

    pipeline = _server(snapshot)["pipeline"]
    card = _card(pipeline, f"{REPO}#{RUNNING[0]}")
    card_text = _text(card)
    assert _qa_lines(card) == []
    assert _links(card) == []
    assert "QA" not in card_text
    assert "BLOCKED" not in card_text
    assert "error" not in card_text.lower()
    assert _script(tmp_path, snapshot)["html"]["pipeline"] == pipeline


def test_the_qa_comment_link_uses_the_qa_runs_comment_not_the_wait_comment(tmp_path: Path) -> None:
    held, run_id = "504", "f" * 32
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, held, state="awaiting-ok")
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
            "VALUES (?, ?, 'h2', 'maxharris1', 'label', '55', ?)",
            (REPO, held, NOW - 60),
        )
        _run(connection, run_id, held, result="PASS", finished_at=NOW - 300, bucket_deleted_at=NOW - 30,
             evidence_dir=f"{EVIDENCE_ROOT}/{run_id}", comment_id=REPORT_COMMENT)
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    snapshot = collect_snapshot(db, log, now=NOW, chart_path=CHART)

    [ticket] = [row for row in snapshot["tickets"] if row["ticket_id"] == held]
    [run] = snapshot["qa"]["runs"]
    assert (ticket["wait"]["comment_id"], run["comment"]) == ("55", REPORT_COMMENT)
    card = _card(_server(snapshot)["pipeline"], f"{REPO}#{held}")
    assert _marks(card) == [[("span", "evidence pruned", None), ("a", "QA comment", _comment_href(held, REPORT_COMMENT))]]


def test_a_run_s_qa_comment_names_the_pr_its_job_reported_on(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, REPORTED[0], state="ship")
        connection.execute(
            "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, '#77', '1462')",
            (REPO, REPORTED[0]),
        )
        _run(connection, REPORTED[1], REPORTED[0], result="PASS", finished_at=NOW - 300, comment_id=REPORT_COMMENT)
        add_job(connection, f"j-{REPORTED[1][:8]}", action="qa", recipient="qa", repo=REPO, ticket_id=REPORTED[0],
                state="done", detail=json.dumps({"pr_number": "1338"}))
    snapshot = collect_snapshot(db, tmp_path / "poller.log", now=NOW, chart_path=CHART)
    assert [run["pr"] for run in snapshot["qa"]["runs"]] == ["1338"]
    card = _card(_server(snapshot)["pipeline"], f"{REPO}#{REPORTED[0]}")
    assert [marks[-1] for marks in _marks(card)] == [("a", "QA comment", _comment_href("1338", REPORT_COMMENT))]


@layout.needs_node
def test_the_script_links_a_run_s_qa_comment_to_its_job_s_pr(tmp_path: Path, snapshot: dict) -> None:
    changed = copy.deepcopy(snapshot)
    for run in changed["qa"]["runs"]:
        run["pr"] = "1338"
    pipeline = _script(tmp_path / "board", changed)["html"]["pipeline"]
    assert pipeline == _server(changed)["pipeline"]
    assert f'href="{_comment_href("1338", REPORT_COMMENT)}"' in pipeline


CLAUDE_URL = "https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0"
CURSOR_URL = "https://cursor.com/agents/bc-3f2a9c1e-7b4d-4e2a-9c1f-0a1b2c3d4e5f"


@pytest.mark.parametrize("url", [
    CLAUDE_URL,
    CURSOR_URL,
    "https://cursor.com/agents?id=bc-1",
    AGENT_URL,
    "https://192.168.1.10/session",
    "https://cursor.com./agents/bc-1",
])
def test_an_https_agent_url_with_nothing_secret_in_it_is_kept(url: str) -> None:
    assert _qa_agent_url(url) == url


@pytest.mark.parametrize("value", [
    None,
    42,
    "",
    "http://cursor.com/agents/bc-1",
    "javascript:alert(1)",
    "HTTPS://cursor.com/agents/bc-1",
    "https://",
    "https:///agents/bc-1",
    "https://user:pw@cursor.com/agents/bc-1",
    "https://cursor.com@evil.example/agents",
    "https://cursor.com/agents/bc 1",
    "https://cursor.com/agents/bc-1\nInjected: header",
    'https://cursor.com/agents/bc-1"onmouseover="x',
    "https://cursor.com/agents/<script>",
    "https://cursor.com/agents/%2e%2e/admin",
    "https://cursor.com/agents?token=abcdef0123",
    "https://cursor.com/agents?access_token=x",
    "https://cursor.com/agents/ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "https://cursor.com/agents/eyJhbGciOiJIUzI1NiJ9.e30",
    "https://cursor.com/" + "a" * 600,
    "https://example.invalid:abc/session",
    "https://cursor.com:99999/agents/bc-1",
    "https://cursor.com:1:2/agents/bc-1",
    "https://192.168.1.256/session",
    "https://1.2.3.4.5/session",
    "https://cursor.256/agents/bc-1",
    "https://cursor.0x/agents/bc-1",
    "https://cursor..com/agents/bc-1",
    "https://.cursor.com/agents/bc-1",
])
def test_an_agent_url_that_is_not_plain_https_or_carries_a_secret_is_null(value: object) -> None:
    assert _qa_agent_url(value) is None


def _telemetry(connection, job_id: str, replay_dir: str | None) -> None:
    telemetry.ensure_table(connection)
    connection.execute(
        "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, events, "
        "turns, tool_calls, files_touched, commands, test_runs, tokens_in, tokens_cached, tokens_out, cost_usd, "
        "steps, replay_dir) VALUES (?, 'qa', 'cursor-cloud', ?, ?, ?, 0, 0, 0, '{}', 0, 0, 0, 0, 0, 0, 0, '[]', ?)",
        (job_id, REPO, NOW - 600, NOW - 60, replay_dir),
    )


LANE_RUN = "e" * 32
ACTIVE_CLAUDE, ACTIVE_CURSOR, CLOSED_CURSOR, CLOSED_CLAUDE, OLD = (str(n) * 32 for n in range(1, 6))


def _lanes_db(connection) -> None:
    _run(connection, LANE_RUN, RUNNING[0], state="running", started_at=NOW - 700)
    _lane(connection, LANE_RUN, 0, ["qa-1"], lane_id=ACTIVE_CLAUDE, state="running", agent_url=CLAUDE_URL,
          started_at=NOW - 600)
    _lane(connection, LANE_RUN, 1, ["qa-2"], lane_id=ACTIVE_CURSOR, runner="cursor-cloud", state="launching",
          agent_url=CURSOR_URL, started_at=NOW - 300)
    _lane(connection, LANE_RUN, 2, ["qa-3"], lane_id=CLOSED_CURSOR, runner="cursor-cloud",
          agent_url="https://cursor.com/agents?token=abcdef0123", finished_at=NOW - 60)
    _lane(connection, LANE_RUN, 3, ["qa-4"], lane_id=CLOSED_CLAUDE, state="dropped", agent_url=None,
          finished_at=NOW - 30)
    _lane(connection, LANE_RUN, 4, ["qa-5"], lane_id=OLD, state="timed-out", agent_url=CLAUDE_URL,
          finished_at=NOW - QA_LANE_WINDOW - 1)


def _lane_entry(lane_id: str, lane_no: int, runner: str, state: str, agent_url: str | None,
                has_stream: bool) -> dict:
    return {"repo": REPO, "ticket_id": RUNNING[0], "run": [LANE_RUN[:16], LANE_RUN[16:]],
            "lane": [lane_id[:16], lane_id[16:]], "lane_no": lane_no, "runner": runner, "state": state,
            "agent_url": agent_url, "has_stream": has_stream}


def test_lanes_list_active_lanes_then_recently_closed_ones_with_links_for_both_runners(tmp_path: Path) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        _telemetry(connection, ACTIVE_CURSOR, "/srv/replay/qa/" + ACTIVE_CURSOR)
        _telemetry(connection, ACTIVE_CLAUDE, "")
        _telemetry(connection, CLOSED_CURSOR, None)
        _telemetry(connection, "j-" + CLOSED_CLAUDE, "/srv/replay/claude-bot/other-job")

    snapshot = _one_ticket(tmp_path, build)
    assert snapshot["qa"]["lanes"] == [
        _lane_entry(ACTIVE_CURSOR, 1, "cursor-cloud", "launching", CURSOR_URL, True),
        _lane_entry(ACTIVE_CLAUDE, 1, "claude-cloud", "running", CLAUDE_URL, False),
        _lane_entry(CLOSED_CLAUDE, 1, "claude-cloud", "dropped", None, False),
        _lane_entry(CLOSED_CURSOR, 1, "cursor-cloud", "reported", None, False),
    ]
    shown = json.dumps(snapshot)
    assert "abcdef0123" not in shown and "/srv/replay" not in shown


def test_a_lane_whose_agent_url_has_a_malformed_host_gets_no_link(tmp_path: Path) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        connection.execute(
            "UPDATE qa_lanes SET agent_url = 'https://192.168.1.256/session' WHERE lane_id = ?", (ACTIVE_CURSOR,)
        )

    [lane, *_] = _one_ticket(tmp_path, build)["qa"]["lanes"]
    assert (lane["lane"][0], lane["agent_url"]) == (ACTIVE_CURSOR[:16], None)


def test_only_the_newest_recently_closed_lanes_are_listed(tmp_path: Path) -> None:
    def build(connection) -> None:
        _run(connection, LANE_RUN, RUNNING[0], result="PASS", finished_at=NOW - 10)
        for n in range(RECENT_QA_LANES + 5):
            _lane(connection, LANE_RUN, n, ["qa-1"], lane_id=f"{n:032x}", finished_at=NOW - 100 - n)

    lanes = _one_ticket(tmp_path, build)["qa"]["lanes"]
    assert [lane["lane"] for lane in lanes] == [
        [f"{n:032x}"[:16], f"{n:032x}"[16:]] for n in range(RECENT_QA_LANES)
    ]


def test_lanes_order_and_cut_off_sqlite_datetime_stamps_like_numeric_ones(tmp_path: Path) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        connection.execute(
            "UPDATE qa_lanes SET started_at = datetime(started_at, 'unixepoch') WHERE lane_id = ?", (ACTIVE_CLAUDE,)
        )
        connection.execute(
            "UPDATE qa_lanes SET finished_at = datetime(finished_at, 'unixepoch') WHERE lane_id = ?", (OLD,)
        )

    lanes = _one_ticket(tmp_path, build)["qa"]["lanes"]
    assert [lane["lane"][0] for lane in lanes] == [
        lane_id[:16] for lane_id in (ACTIVE_CURSOR, ACTIVE_CLAUDE, CLOSED_CLAUDE, CLOSED_CURSOR)
    ]


@pytest.mark.parametrize("telemetry_table", [None, "CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY)"])
def test_without_the_telemetry_table_or_its_replay_dir_column_no_lane_has_a_stream(
    tmp_path: Path, telemetry_table: str | None
) -> None:
    def build(connection) -> None:
        connection.execute("DROP TABLE IF EXISTS job_telemetry")
        if telemetry_table is not None:
            connection.execute(telemetry_table)
            connection.execute("INSERT INTO job_telemetry (job_id) VALUES (?)", (ACTIVE_CURSOR,))
        _lanes_db(connection)

    lanes = _one_ticket(tmp_path, build)["qa"]["lanes"]
    assert [(lane["state"], lane["has_stream"]) for lane in lanes] == [
        ("launching", False), ("running", False), ("dropped", False), ("reported", False),
    ]
