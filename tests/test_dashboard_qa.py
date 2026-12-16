from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib import telemetry
from lib.dashboard import QA_LANE_WINDOW, RECENT_QA_LANES, _qa_agent_url, _qa_lanes, collect_snapshot
from lib.dashboard_pages import common
from lib.orch_yml import OrchConfig, QaWorkerConfig
from lib.qa_evidence import QaPage, serve_qa
from tests import test_dashboard_push as push
from tests.test_dashboard import NOW, add_job, add_ticket, make_db
from tests.test_qa_evidence_page import Page
from tests.dashboard_test_support import (
    AGENT_URL,
    CHART,
    EVIDENCE_ROOT,
    QA_REPO as REPO,
    _dom,
    _dom_text as _text,
    _lane,
    _legacy_run,
    _run,
)

RUNNING = ("500", "run-500")
REPORTED = ("501", "0123456789abcdef" * 2)
SHOOTOUT = ("501", "fedcba9876543210" * 2)
NO_QA = "502"
CAP = 2
REPORT_COMMENT, SHOOTOUT_COMMENT = "9001", "9002"


@pytest.fixture
def archive_db(tmp_path: Path):
    path = tmp_path / "orch.db"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        yield connection


def _archive_page(tmp_path: Path, parts: tuple[str, ...] = ()) -> Page:
    with serve_qa(tmp_path / "orch.db", tmp_path / "evidence", "run-1", parts) as direct:
        assert isinstance(direct, QaPage)
    pushed = push._on_pc(tmp_path)["run-1/index.html"].decode()
    assert pushed == direct.html
    assert str(tmp_path) not in pushed and AGENT_URL not in pushed and "session-marker" not in pushed
    page = Page(pushed)
    assert not {"script", "form", "button"} & set(page.tags)
    assert "acme/shop#12" in page.body_text and "run-1" in page.body_text
    assert page.links.count(("a", "/ticket.html#t=acme%2Fshop%2312&qa=run-1")) == 1
    return page


@pytest.mark.parametrize("state, reason", [
    ("queued", "QA is still running"),
    ("running", "QA is still running"),
    ("reported", "No evidence captured for this run."),
    ("legacy", "stored in a layout this page does not open"),
])
def test_archive_notice_preserves_run_and_reason(archive_db, tmp_path: Path, state: str, reason: str) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    if state == "legacy":
        folder = push._settled(archive_db, root, "run-1").rename(root / "run-1")
        archive_db.execute("UPDATE qa_runs SET evidence_dir = ?", (str(folder),))
    else:
        _run(archive_db, "run-1", "12", repo="acme/shop", state=state, reason="session-marker")
    _lane(archive_db, "run-1", 0, ["qa-1"])
    archive_db.commit()
    push._push_evidence(archive_db, root, tmp_path)
    page = _archive_page(tmp_path)
    assert reason in page.body_text and len(page.links) == 1
    assert list(push._on_pc(tmp_path)) == ["run-1/index.html"]
    assert push._steps(push._push_evidence(archive_db, root, tmp_path)[0]) == []


def test_archive_notices_follow_state_only_for_configured_projects(archive_db, tmp_path: Path) -> None:
    root = tmp_path / "evidence"
    _run(archive_db, "run-1", "12", repo="acme/shop", state="running")
    _run(archive_db, "other", "13", repo="other/project")
    archive_db.commit()
    push._push_evidence(archive_db, root, tmp_path)
    assert "QA is still running" in _archive_page(tmp_path).body_text

    archive_db.execute("UPDATE qa_runs SET state = 'reported' WHERE run_id = 'run-1'")
    archive_db.commit()
    push._push_evidence(archive_db, root, tmp_path)
    assert "No evidence captured" in _archive_page(tmp_path).body_text
    assert list(push._on_pc(tmp_path)) == ["run-1/index.html"]


def test_archive_reframes_an_old_copy_once_and_refreshes_the_verdict(archive_db, tmp_path: Path) -> None:
    root = tmp_path / "evidence"
    folder = push._settled(archive_db, root, "run-1")
    lane = folder / "lane-1"
    (lane / "manifest.json").write_text(json.dumps({"files": [
        {"path": "s-1/after-screenshot.png"}, {"path": "s-1/expired.png"},
    ]}))
    push._push_evidence(archive_db, root, tmp_path)
    index = tmp_path / "pc/factory-dashboard/qa/run-1/index.html"
    index.write_text("<h1>QA run run-1</h1>")
    store = tmp_path / ".qa-push.json"
    old = json.loads(store.read_bytes())
    rows = sorted(
        f"{path.relative_to(folder)}\t{path.stat().st_size}\t{path.stat().st_mtime_ns}\n"
        for path in folder.rglob("*") if path.is_file()
    )
    old["sent"]["run-1"] = hashlib.sha256("".join(rows).encode()).hexdigest()
    store.write_text(json.dumps(old))

    push._push_evidence(archive_db, root, tmp_path)
    page = _archive_page(tmp_path)
    assert "Lane 1" in page.body_text and "qa-1" in page.body_text
    assert "s-1/expired.png: evidence recycled or missing" in page.body_text
    assert ("img", "run-1/lane-1/s-1/after-screenshot.png") in page.links
    assert push._steps(push._push_evidence(archive_db, root, tmp_path)[0]) == []

    archive_db.execute("UPDATE qa_runs SET result = 'PASS'")
    archive_db.commit()
    push._push_evidence(archive_db, root, tmp_path)
    assert "QA run r1 · PASS" in _archive_page(tmp_path).body_text


@pytest.mark.parametrize("storage", [True, False])
def test_archive_pruning_revokes_old_manifest_urls_once_the_folder_is_known_gone(
    archive_db, tmp_path: Path, storage: bool,
) -> None:
    root = tmp_path / "evidence"
    folder = push._settled(archive_db, root, "run-1")
    push._push_evidence(archive_db, root, tmp_path)
    sent = push._on_pc(tmp_path)
    assert "run-1/lane-1/manifest.json" in sent
    push._prune(archive_db, "run-1")
    shutil.rmtree(folder)
    _, lines = push._push_evidence(archive_db, root, tmp_path, roots=None if storage else {})
    if not storage:
        assert push._on_pc(tmp_path) == sent
        assert lines == ["dashboard push: qa run run-1 held: no qa_storage for acme/shop"]
        return
    assert list(push._on_pc(tmp_path)) == ["run-1/index.html"]
    page = _archive_page(tmp_path, ("lane-1", "manifest.json"))
    assert "Evidence pruned for this run." in page.body_text and len(page.links) == 1
    assert lines == []


def test_archive_without_storage_revokes_old_manifest_urls_of_a_run_with_no_evidence_dir(
    archive_db, tmp_path: Path,
) -> None:
    root = tmp_path / "evidence"
    folder = push._settled(archive_db, root, "run-1")
    push._push_evidence(archive_db, root, tmp_path)
    assert "run-1/lane-1/manifest.json" in push._on_pc(tmp_path)
    archive_db.execute("UPDATE qa_runs SET evidence_dir = NULL")
    push._prune(archive_db, "run-1")
    shutil.rmtree(folder)
    _, lines = push._push_evidence(archive_db, root, tmp_path, roots={})
    assert list(push._on_pc(tmp_path)) == ["run-1/index.html"]
    page = _archive_page(tmp_path, ("lane-1", "manifest.json"))
    assert "No evidence captured for this run." in page.body_text and len(page.links) == 1
    assert lines == []


def test_archive_pruned_notice_survives_a_full_media_budget(archive_db, tmp_path: Path) -> None:
    root = tmp_path / "evidence"
    folder = push._settled(archive_db, root, "run-1")
    push._closed(archive_db, "12", "merged", NOW)
    push._prune(archive_db, "run-1")
    shutil.rmtree(folder)
    push._settled(archive_db, root, "run-open", ticket="13")
    push._push_evidence(archive_db, root, tmp_path, budget_bytes=1)
    assert "Evidence pruned" in _archive_page(tmp_path).body_text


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
         "state": "running", "scope": "full", "result": None, "lanes": 2, "lane_nos": [1], "passed": None, "total": None,
         "elapsed_seconds": 125, "run": None, "evidence": "none", "evidence_label": "no evidence", "comment": None,
         "pr": None, "scenarios": [], "media": []},
        {"repo": REPO, "ticket_id": REPORTED[0], "runner": "claude-cloud", "arm": "primary",
         "state": "reported", "scope": "full", "result": "PASS", "lanes": 2, "lane_nos": [1], "passed": 3, "total": 4,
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
         "state": "reported", "scope": "full", "result": "FAIL", "lanes": 1, "lane_nos": [1], "passed": 0, "total": 1,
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


def _key(repo: str, ticket_id: str) -> str:
    return f"{repo}#{ticket_id}".casefold()


def _qa_card(snapshot: dict, key: str) -> dict:
    [row] = [row for row in snapshot["tickets"] if _key(row["repo"], row["ticket_id"]) == key.casefold()]
    runs = [run for run in snapshot["qa"]["runs"] if _key(run["repo"], run["ticket_id"]) == key.casefold()]
    return _dom('<div class="tk-body">' + "".join(common.qa_run_line(row, run) for run in runs) + "</div>")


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
    card = _qa_card(snapshot, f"{REPO}#{RUNNING[0]}")
    assert _qa_lines(card) == ["QAclaude-cloudrunning · full · 2 lanesno evidence2m 05s"]
    assert _marks(card) == [[("span", "no evidence", None)]]
    assert _links(card) == []


def test_ac1_ac2_a_reported_head_shows_scenarios_evidence_and_primary_before_shootout(snapshot: dict) -> None:
    card = _qa_card(snapshot, f"{REPO}#{REPORTED[0]}")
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
    issue = _qa_card(_with_ticket_refs(snapshot, REPORTED[0], pr=None, source="#77"), key)
    assert [marks[-1] for marks in _marks(issue)] == [
        ("a", "QA comment", _comment_href("77", REPORT_COMMENT)),
        ("a", "QA comment", _comment_href("77", SHOOTOUT_COMMENT)),
    ]
    bare = _qa_card(_with_ticket_refs(snapshot, REPORTED[0], pr=None, source=None), key)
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
    card = _qa_card(_malformed(snapshot), f"{REPO}#{REPORTED[0]}")
    assert _marks(card) == [[("a", "evidence", f"/qa/runs/{REPORTED[1]}")]] + [[("span", "", None)]] * 7


def test_ac1_the_chip_tone_follows_state_and_result(snapshot: dict) -> None:
    rows = {_key(row["repo"], row["ticket_id"]): row for row in snapshot["tickets"]}
    lines = "".join(common.qa_run_line(rows[_key(run["repo"], run["ticket_id"])], run)
                    for run in snapshot["qa"]["runs"])
    tones = re.findall(r'<span class="chip (\w+)">(QA[^<]*)</span>', lines)
    assert tones == [("accent", "QA"), ("ok", "QA PASS"), ("bad", "QA FAIL")]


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
    card = _qa_card(snapshot, f"{REPO}#{RUNNING[0]}")
    assert _qa_lines(card) == ["QA PASSclaude-cloudreported · full · 3 lanes · 2/2 scenariosno evidence10m 00s"]
    assert _marks(card) == [[("span", "no evidence", None)]]


def test_lane_nos_are_the_runs_lane_numbers_base_checks_included(tmp_path: Path) -> None:
    run_id = "e" * 32

    def build(connection) -> None:
        _run(connection, run_id, RUNNING[0], result="PASS", finished_at=NOW - 300)
        _lane(connection, run_id, 0, ["qa-1"], results={"qa-1": "verified"}, lane_no=1)
        _lane(connection, run_id, 0, ["qa-1"], attempt=2, results={"qa-1": "verified"}, lane_no=3)
        _lane(connection, run_id, 1, ["qa-1"], kind="base-check", results={"qa-1": "verified"}, lane_no=2)

    [run] = _one_ticket(tmp_path, build)["qa"]["runs"]
    assert (run["lanes"], run["lane_nos"]) == (1, [1, 2, 3])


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
    card = _qa_card(snapshot, f"{REPO}#{RUNNING[0]}")
    assert _qa_lines(card) == []
    assert _links(card) == []


def _no_scenarios(connection) -> None:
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


def test_qa_no_scenarios_renders_clean_card_and_classifies_rejected_rerun(tmp_path: Path) -> None:
    snapshot = _one_ticket(tmp_path, _no_scenarios)
    assert snapshot["qa"]["runs"] == []
    assert [
        (row["outcome"], row["kind"]) for row in snapshot["poller"]["verdicts"]
    ] == [("rejected-qa-no-scenarios", "rejected")]

    card = _qa_card(snapshot, f"{REPO}#{RUNNING[0]}")
    card_text = _text(card)
    assert _qa_lines(card) == []
    assert _links(card) == []
    assert "QA" not in card_text
    assert "BLOCKED" not in card_text
    assert "error" not in card_text.lower()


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
    card = _qa_card(snapshot, f"{REPO}#{held}")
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
    card = _qa_card(snapshot, f"{REPO}#{REPORTED[0]}")
    assert [marks[-1] for marks in _marks(card)] == [("a", "QA comment", _comment_href("1338", REPORT_COMMENT))]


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
                has_stream: bool, scenarios: list[str]) -> dict:
    return {"repo": REPO, "ticket_id": RUNNING[0], "run": [LANE_RUN[:16], LANE_RUN[16:]],
            "lane": [lane_id[:16], lane_id[16:]], "lane_no": lane_no, "runner": runner, "state": state,
            "agent_url": agent_url, "has_stream": has_stream, "scenarios": scenarios}


def test_lanes_list_active_lanes_then_recently_closed_ones_with_links_for_both_runners(tmp_path: Path) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        _telemetry(connection, ACTIVE_CURSOR, "/srv/replay/qa/" + ACTIVE_CURSOR)
        _telemetry(connection, ACTIVE_CLAUDE, "")
        _telemetry(connection, CLOSED_CURSOR, None)
        _telemetry(connection, "j-" + CLOSED_CLAUDE, "/srv/replay/claude-bot/other-job")

    snapshot = _one_ticket(tmp_path, build)
    lanes = snapshot["qa"]["lanes"]
    assert [lane["telemetry"] and lane["telemetry"]["job"] for lane in lanes] == [
        ACTIVE_CURSOR[:8], ACTIVE_CLAUDE[:8], None, None,
    ]
    assert [lane["elapsed_seconds"] for lane in lanes] == [300, 600, 570, 540]
    assert [{k: v for k, v in lane.items() if k not in ("telemetry", "elapsed_seconds")} for lane in lanes] == [
        _lane_entry(ACTIVE_CURSOR, 1, "cursor-cloud", "launching", CURSOR_URL, True, ["qa-2"]),
        _lane_entry(ACTIVE_CLAUDE, 1, "claude-cloud", "running", CLAUDE_URL, False, ["qa-1"]),
        _lane_entry(CLOSED_CLAUDE, 1, "claude-cloud", "dropped", None, False, ["qa-4"]),
        _lane_entry(CLOSED_CURSOR, 1, "cursor-cloud", "reported", None, False, ["qa-3"]),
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
    assert [(lane["state"], lane["has_stream"], lane["telemetry"]) for lane in lanes] == [
        ("launching", False, None), ("running", False, None), ("dropped", False, None), ("reported", False, None),
    ]


@pytest.mark.parametrize(("stored", "published"), [
    (json.dumps(["qa-1", "s-2"]), ["qa-1", "qa-2"]),
    (json.dumps(["qa-" + "x" * 100]), ["qa-" + "x" * 60 + "…"]),
    ("not json", []),
    ('{"a": 1}', []),
    ('[1, null, " "]', []),
])
def test_lane_scenarios_are_validated_ids_or_empty(tmp_path: Path, stored: str | None, published: list[str]) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        connection.execute("UPDATE qa_lanes SET scenarios = ? WHERE lane_id = ?", (stored, ACTIVE_CURSOR))

    [lane, *_] = _one_ticket(tmp_path, build)["qa"]["lanes"]
    assert lane["lane"][0] == ACTIVE_CURSOR[:16]
    assert lane["scenarios"] == published
    assert all(len(sid) <= 64 for sid in lane["scenarios"])


def test_lanes_with_null_scenarios_read_as_no_scenarios() -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE qa_lanes (lane_id TEXT, run_id TEXT, lane_no INTEGER, runner TEXT, state TEXT, "
        "agent_url TEXT, started_at REAL, finished_at REAL, scenarios TEXT)"
    )
    connection.execute(
        "INSERT INTO qa_lanes (lane_id, run_id, lane_no, runner, state, started_at) "
        "VALUES (?, ?, 1, 'claude-cloud', 'running', ?)",
        (ACTIVE_CLAUDE, LANE_RUN, NOW - 60),
    )
    [lane] = _qa_lanes(connection, {"qa_lanes"}, NOW)
    assert (lane["scenarios"], lane["telemetry"]) == ([], None)


def test_a_qa_lanes_table_without_a_scenarios_column_publishes_no_scenarios(tmp_path: Path) -> None:
    reported = "d" * 32

    def build(connection) -> None:
        _lanes_db(connection)
        _run(connection, reported, RUNNING[0], head="h1", result="PASS", finished_at=NOW - 900)
        _lane(connection, reported, 0, ["qa-1"], results={"qa-1": "verified"})
        connection.execute("ALTER TABLE qa_lanes DROP COLUMN scenarios")

    snapshot = _one_ticket(tmp_path, build)
    lanes = snapshot["qa"]["lanes"]
    assert lanes and all(lane["scenarios"] == [] for lane in lanes)
    assert all(run["total"] in (None, 0) for run in snapshot["qa"]["runs"])


def _skeleton_telemetry(connection, lane_id: str, events: int) -> None:
    telemetry.ensure_table(connection)
    connection.execute(
        "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, events, "
        "turns, tool_calls, files_touched, commands, test_runs, tokens_in, tokens_cached, tokens_out, steps, "
        "replay_dir, parent_job_id) VALUES (?, 'qa', 'cursor-cloud', ?, ?, ?, ?, ?, 0, '{}', 0, 0, 0, 0, 0, 0, "
        "'[]', ?, 'j')",
        (lane_id, REPO, NOW - 300, NOW - 5, 295.0, events, "/srv/replay/qa/" + lane_id),
    )


def test_open_lane_telemetry_matches_the_lane_id_exactly(tmp_path: Path) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        _skeleton_telemetry(connection, ACTIVE_CURSOR, 7)
        _telemetry(connection, ACTIVE_CLAUDE[:8], None)
        _telemetry(connection, "j-" + ACTIVE_CLAUDE, None)

    snapshot = _one_ticket(tmp_path, build)
    cursor, claude, *closed = snapshot["qa"]["lanes"]
    assert (cursor["runner"], claude["runner"]) == ("cursor-cloud", "claude-cloud")
    live = cursor["telemetry"]
    assert live["job"] == ACTIVE_CURSOR[:8]
    assert (live["events"], live["elapsed_seconds"], live["cost_usd"], live["finished"]) == (7, 295, None, False)
    assert (live["live_activity"], live["plan"], live["attention"], live["subagents"]) == (None, None, None, None)
    assert live["has_stream"] is True
    assert claude["telemetry"] is None
    assert [lane["telemetry"] for lane in closed] == [None, None]
    assert "/srv/replay" not in json.dumps(snapshot)


def test_finished_lanes_never_carry_telemetry(tmp_path: Path) -> None:
    def build(connection) -> None:
        _lanes_db(connection)
        for lane_id in (CLOSED_CURSOR, CLOSED_CLAUDE):
            _skeleton_telemetry(connection, lane_id, 3)

    lanes = _one_ticket(tmp_path, build)["qa"]["lanes"]
    assert [(lane["state"], lane["telemetry"]) for lane in lanes[2:]] == [("dropped", None), ("reported", None)]
