import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest

from lib import job_detail, qa_cloud, routing_settings
from lib.factory_md import QaAllocation, QaConfig, load_factory_md
from lib.handoff import parse_comment
from lib.qa_cloud import CIRCUIT_BACKOFF_SECONDS
from lib.qa_mixed_policy import EffectivePreview, SavedQaMix, preview_distribution
from lib.qa_runners import claude_cloud
from lib.qa_runners import LaunchFailed
from lib.role_router import load_routing_yml
from scripts.qa_routing_explain import _mix_preview, _read_mix_evidence, _text, explain, main
from tests.qa_support import HEAD_A, HEAD_B, REPO, TICKET, Harness, ready, scenarios, verdict
from tests.test_dispatch_qa import (
    CLAUDE_ONLY, CURSOR_MIX, CURSOR_ONLY_R2, MIX, MixSource, _fallback_lab, _publish, _set_allocation,
)
from tests.test_qa_cloud import Lab, _audit, _enqueue_assigned, _ready_thread, _set_backoff, _setup_streak

ROOT = Path(__file__).resolve().parents[1]
FACTORY = """---
base_branch: main
tickets: github
builder: {harness: claude}
reviewer: {harness: codex}
review: {rounds: {low: 1, high: 3}, verify: none}
ship: handoff
skills: []
qa:
  enabled: true
  gate: block
  runners: [claude-cloud, cursor-cloud]
  claude_cloud: {environment: factory-qa}
  cursor_cloud: {environment: factory-qa}
  profile: none
  lane: {boot: echo, base_url: 'http://localhost'}
---
"""


MEDIUM_POOL = (
    ("cursor", "grok-4.7-xhigh", "medium", 40),
    ("claude", "claude-opus-5-5", "medium", 30),
    ("gemini", "gemini-4-neon", "medium", 30),
)


def save_mix(db: Path, qa_pool: tuple[tuple[str, str, str, int], ...] = MEDIUM_POOL) -> None:
    routing, findings = load_routing_yml()
    assert routing, findings
    shares = {
        name: {"difficulty": "any", "build": 25, "review": 25}
        for name in ("claude", "codex", "cursor", "gemini")
    }
    pool = []
    for name, model, effort, percent in qa_pool:
        shares[name]["qa"] = percent
        pool.append({"harness": name, "model": model, "effort": effort})
    outcome = routing_settings.change(
        db, routing, request_id="mix", actor="operator", approver="operator",
        action="save", expect=None, value={"shares": shares, "pools": {"qa": pool}}, now=1,
    )
    assert outcome.result == "applied", outcome


def cli(factory: Path, db: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, ROOT / "scripts/qa_routing_explain.py", "--factory-md", factory,
         "--db", db, "--repo", REPO, "--ticket", TICKET, *args],
        text=True, capture_output=True, cwd=factory.parent,
    )


def test_explain_1_shares_beside_runner_order(tmp_path: Path) -> None:
    db = tmp_path / "snapshot.db"
    save_mix(db)
    before = db.read_bytes()
    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY)
    config, findings = load_factory_md(factory)
    assert config and config.qa, findings
    run = Harness(tmp_path, config.qa)
    primary, assignment = run.dispatcher.qa._primary(config.qa, run.thread.base)
    assert primary == "claude-cloud" and assignment is None

    result = cli(factory, db, "--format", "json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["requested"] == {"source": "routing v1", "percent": {"cursor": 40, "claude": 30, "gemini": 30}}
    assert report["policy"] == "qa.runners order"
    assert report["blocking"] == "block"
    rows = report["runners"]
    assert [(row["runner"], row["eligibility"], row["model"]) for row in rows[:2]] == [
        ("claude-cloud", "primary", "unknown"), ("cursor-cloud", "fallback", "unknown"),
    ]
    assert {row["harness"]: row["eligibility"] for row in rows}["gemini"] == "unsupported"
    assert report["tickets"][0]["prediction"] == {"primary": primary, "fallbacks": ["cursor-cloud"]}
    assert db.read_bytes() == before


def test_text_follows_project_order_and_gate_without_a_saved_mix(tmp_path: Path) -> None:
    db = tmp_path / "snapshot.db"
    with closing(sqlite3.connect(db)) as connection:
        routing_settings.ensure_table(connection)
    factory = tmp_path / "factory.md"
    reversed_order = FACTORY.replace("claude-cloud, cursor-cloud", "cursor-cloud, claude-cloud")
    factory.write_text(reversed_order.replace("gate: block", "gate: report"))
    result = cli(factory, db)
    assert result.returncode == 0, result.stderr
    assert "Requested QA shares (defaults): none" in result.stdout
    assert "qa.gate: report" in result.stdout
    assert "1. cursor-cloud: primary" in result.stdout
    assert "predicted primary: cursor-cloud | fallbacks: claude-cloud" in result.stdout


def test_requires_a_standalone_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY)
    db = tmp_path / "snapshot.db"
    assert cli(factory, db).returncode == 2
    assert not db.exists()
    save_mix(db)
    alias = tmp_path / "alias.db"
    alias.symlink_to(db)
    monkeypatch.setenv("ORCH_DB", str(db))
    refused = cli(factory, alias)
    assert refused.returncode == 2 and not refused.stdout
    assert "ORCH_DB" in refused.stderr
    monkeypatch.delenv("ORCH_DB")
    (tmp_path / "snapshot.db-wal").touch()
    assert cli(factory, db).returncode == 2


HALF = QaAllocation(1, (("claude-cloud", 50), ("cursor-cloud", 50)))


def snapshot_with_mix(
    source: Path, db: Path, qa_pool: tuple[tuple[str, str, str, int], ...] = MEDIUM_POOL, *, journal_mode: str = "DELETE",
) -> Path:
    with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(db)) as copy:
        live.backup(copy)
    save_mix(db, qa_pool)
    with closing(sqlite3.connect(db)) as copy:
        copy.execute(f"PRAGMA journal_mode = {journal_mode}")
    return db


def explain_snapshot(
    qa: QaConfig | None, db: Path, tickets: list[str], *, as_of: float | None = None, repo: str = REPO,
) -> dict:
    routing, findings = load_routing_yml()
    assert routing, findings
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        return explain(qa, routing, connection, repo, tickets, as_of=as_of)


def dispatcher_primary(lab: Lab, qa: QaConfig, ticket: str) -> str:
    return lab.run.dispatcher.qa._primary(qa, replace(lab.run.thread.base, ticket_id=ticket))[0]


def test_explain_2_allocation_matches_dispatcher(tmp_path: Path) -> None:
    lab = Lab(tmp_path, runners=("claude-cloud", "cursor-cloud"), allocation=HALF)
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")
    qa = lab.run.thread.base.factory.qa
    tickets = [str(number) for number in range(1, 9)]

    report = explain_snapshot(qa, db, tickets)

    chosen = [dispatcher_primary(lab, qa, ticket) for ticket in tickets]
    assert [ticket["prediction"]["primary"] for ticket in report["tickets"]] == chosen
    assert set(chosen) == {"claude-cloud", "cursor-cloud"}
    assert report["policy"] == "qa.allocation r1"
    assert report["requested"]["percent"] == {"cursor": 40, "claude": 30, "gemini": 30}


def test_explain_2_recorded_fallback_then_settings_change(tmp_path: Path) -> None:
    lab, original = _fallback_lab(tmp_path)
    lab.tick(4)
    assert [job["runner"] for job in lab.run.qa_jobs()] == ["claude-cloud"]
    _set_allocation(lab, CURSOR_ONLY_R2)
    qa = lab.run.thread.base.factory.qa
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")

    report = explain_snapshot(qa, db, [TICKET])

    [ticket] = report["tickets"]
    assert ticket["recorded"] == {
        "assigned": "claude-cloud", "actual": "cursor-cloud", "reason": "launch-usage-limit",
        "state": ticket["recorded"]["state"], "same_policy": False,
    }
    assert ticket["prediction"]["primary"] == "cursor-cloud" == dispatcher_primary(lab, qa, TICKET)
    assert report["policy"] == "qa.allocation r2"
    text = _text(report)
    assert "Ticket 1 recorded: assigned claude-cloud | actual cursor-cloud | reason launch-usage-limit" in text
    assert "same policy: no" in text


def test_explain_2_missing_records_never_prove_launch(tmp_path: Path) -> None:
    lab, _original = _fallback_lab(tmp_path)
    qa = lab.run.thread.base.factory.qa
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")

    report = explain_snapshot(qa, db, [TICKET, "999"])

    queued, absent = report["tickets"]
    assert queued["recorded"]["assigned"] == "claude-cloud"
    assert queued["recorded"]["actual"] is None
    assert queued["recorded"]["same_policy"] is True
    assert absent["recorded"] is None
    text = _text(report)
    assert "Ticket 1 recorded: assigned claude-cloud | actual not observed | reason none" in text
    assert "Ticket 2 recorded: none" in text
    assert "launch" not in text

    routing_only = tmp_path / "routing-only.db"
    save_mix(routing_only)
    assert explain_snapshot(qa, routing_only, [TICKET])["tickets"][0]["recorded"] == "unreadable"


def _with_qa(text: str, extra: str) -> str:
    return text.removesuffix("---\n") + extra + "---\n"


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _five_reports(tmp_path: Path, allocation: QaAllocation | None, *, fifth_passes: bool = False) -> Lab:
    lab = Lab(tmp_path, lanes=1, gate="block", runners=("claude-cloud", "cursor-cloud"), allocation=allocation)
    run = lab.run
    lab.silent.add((0, 1))
    for ticket in ("900", "901", "902", "903"):
        lab.enqueue(ticket=ticket, ids=2)
        lab.worker.tick()
        run.now[0] += 300
        lab.worker.tick()
    assert run.rows("SELECT * FROM qa_runner_backoff") == []
    _ready_thread(lab)
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    if fifth_passes:
        lab.silent.clear()
    lab.worker.tick()
    run.now[0] += 30 if fifth_passes else 300
    lab.worker.tick()
    results = [parse_comment(body).as_dict()["result"] for _, body in lab.posted.values()]
    assert results == ["BLOCKED"] * 4 + ["PASS" if fifth_passes else "BLOCKED"]
    assert len(lab.fakes["claude-cloud"].launched) == 5
    assert not lab.fakes["cursor-cloud"].launched
    return lab


def test_fifth_success_avoids_pause(tmp_path: Path) -> None:
    lab = _five_reports(tmp_path, None, fifth_passes=True)
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []


def test_queue_distinguishes_resume_from_independent_ticket_and_new_head(tmp_path: Path) -> None:
    lab = Lab(tmp_path, runners=("claude-cloud", "cursor-cloud"))
    _set_backoff(lab, "claude-cloud")
    for ticket, head in (("1", HEAD_A), ("2", HEAD_A), ("1", HEAD_A), ("2", HEAD_B), ("3", HEAD_A)):
        _enqueue_assigned(lab, ticket, "claude-cloud", head=head)
    lab.tick()
    by_ticket = {job.ticket_id: job for job in _audit(lab).jobs}
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")
    report = explain_snapshot(lab.run.thread.base.factory.qa, db, ["1", "2", "3"], as_of=lab.run.now[0])
    assert [item["queue"]["kind"] for item in report["tickets"]] == ["retry", "new", "new"]
    for ticket, item in zip(("1", "2", "3"), report["tickets"]):
        assert item["recorded"]["state"] == by_ticket[ticket].state == "unserved"
        assert item["queue"]["kind"] == by_ticket[ticket].kind


def test_queue_observation_gaps(tmp_path: Path) -> None:
    lab, _ = _fallback_lab(tmp_path)
    qa = lab.run.thread.base.factory.qa
    now = lab.run.now[0]
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")
    first, absent = explain_snapshot(qa, db, [TICKET, "999"], as_of=now)["tickets"]
    assert first["queue"]["kind"] == "new"
    assert first["queue"]["backoff"] == "missing"
    assert "until" not in first["queue"]
    assert absent["queue"] == "not observed"
    assert explain_snapshot(qa, db, [TICKET], as_of=0)["tickets"][0]["queue"] == "unknown"

    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DROP TABLE qa_runner_backoff")
        connection.execute("UPDATE jobs SET detail = json_set(detail, '$.assignment.fallbacks', json('[]')) "
                           "WHERE action = 'qa'")
    [ticket] = explain_snapshot(qa, db, [TICKET], as_of=now)["tickets"]
    assert ticket["prediction"]["fallbacks"] == ["cursor-cloud"]
    assert ticket["queue"]["fallback_at_claim"] is False
    assert ticket["queue"]["backoff"] == "unknown"
    assert "remaining_seconds" not in ticket["queue"]

    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE jobs SET detail = json_set(detail, '$.assignment.selected.runner', ?) WHERE action = 'qa'",
            (PRIVATE,),
        )
    result = cli(factory, db, "--as-of", _utc(now), "--format", "json")
    assert PRIVATE not in result.stdout + result.stderr
    [ticket] = json.loads(result.stdout)["tickets"]
    assert ticket["recorded"] == ticket["queue"] == "unreadable"
    bad = cli(factory, db, "--as-of", PRIVATE)
    assert bad.returncode == 2 and not bad.stdout and PRIVATE not in bad.stderr


def test_queue_standalone_runner_wide_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    lab, _ = _fallback_lab(tmp_path / "lab", allocation=None)
    now = lab.run.now[0]
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    db = snapshot_with_mix(lab.run.queue.path, snapshot / "snapshot.db")
    factory = snapshot / "factory.md"
    factory.write_text(_with_qa(FACTORY, HALF_YAML))
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("INSERT INTO qa_runner_backoff VALUES ('claude-cloud', ?)", (now + 90,))
        connection.execute("INSERT INTO qa_runner_failures (repo, runner, failures, last_error) "
                           "VALUES (?, 'claude-cloud', 5, ?)", ("other/project", PRIVATE))
        connection.execute("UPDATE jobs SET detail = json_set(detail, '$.spilled', json('[\"brief_text\"]')) "
                           "WHERE action = 'qa'")
    before = _fingerprint(snapshot)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("read outside the standalone inputs")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(job_detail, "_spilled", refuse)
    for output in ("text", "json"):
        argv = ["--factory-md", str(factory), "--db", str(db), "--repo", REPO,
                "--as-of", _utc(now), "--format", output, *(["--ticket", TICKET] * 20)]
        assert main(argv) == 0
        captured = capsys.readouterr()
        assert not captured.err
        assert len(captured.out.encode()) < 12000 and len(captured.out.splitlines()) <= 80
        assert not any(value in captured.out for value in (PRIVATE, REPO, TICKET, "other/project", "circuit-open"))
        if output == "text":
            assert "runner-wide backoff" in captured.out and "fallback availability unknown" in captured.out
            assert "claude-cloud paused for 90s" in captured.out
        else:
            queue = json.loads(captured.out)["tickets"][0]["queue"]
            assert queue["source"] == "project order" and queue["fallback_at_claim"] is False
    assert _fingerprint(snapshot) == before


@pytest.mark.parametrize("allocation,seconds_left,other_project,fallback", [
    pytest.param(None, 1, False, True, id="before-expiry-ordered"),
    pytest.param(None, 1, True, False, id="before-expiry-runner-wide"),
    pytest.param(None, 0, False, False, id="at-expiry-ordered"),
    pytest.param(CLAUDE_ONLY, 1, False, True, id="before-expiry-allocated"),
    pytest.param(CLAUDE_ONLY, 0, False, True, id="at-expiry-allocated"),
])
def test_queued_retry_at_claim(
    tmp_path: Path, allocation: QaAllocation | None, seconds_left: int, other_project: bool, fallback: bool,
) -> None:
    lab = _five_reports(tmp_path, allocation)
    run = lab.run
    until = run.now[0] + 3600
    assert run.rows("SELECT runner, until FROM qa_runner_backoff") == [("claude-cloud", until)]
    assert run.rows(
        "SELECT reason, finished_at - started_at FROM qa_lanes WHERE agent_id IS NOT NULL"
    ) == [("no-result-in-time", 300)] * 5
    comment, (_, body) = list(lab.posted.items())[-1]
    run.post(comment, body)
    run.poll(3)
    [(created,)] = run.rows("SELECT created_at FROM jobs WHERE action = 'qa' AND state = 'queued' AND attempt = 2")
    cutoff = run.now[0] = until - seconds_left
    if other_project:
        with run.queue.connect() as connection:
            connection.execute("UPDATE qa_runner_failures SET repo = 'other/project' WHERE runner = 'claude-cloud'")
        lab.worker.tick()
        assert run.rows("SELECT last_activity_at FROM jobs WHERE state = 'queued'") == [(cutoff,)]
        assert len(lab.launched()) == 5

    db = snapshot_with_mix(run.queue.path, tmp_path / "snapshot.db")
    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY)
    result = cli(factory, db, "--as-of", _utc(cutoff), "--format", "json", "--ticket", "900")
    assert result.returncode == 0, result.stderr
    retry, independent = json.loads(result.stdout)["tickets"]
    assert independent["queue"] == "not queued"
    assert retry["prediction"]["fallbacks"] == ["cursor-cloud"]
    assert retry["queue"] == {
        "kind": "retry", "age_seconds": cutoff - created,
        "source": "persisted assignment" if allocation else "project order",
        "runner": "claude-cloud", "fallback_at_claim": fallback,
        "backoff": "active" if seconds_left else "expired",
        "remaining_seconds": seconds_left, "until": _utc(until), "project_pause": {"state": "missing"},
    }
    if allocation:
        assert retry["recorded"]["actual"] is None
    else:
        assert retry["recorded"] is None
    text = cli(factory, db, "--as-of", _utc(cutoff)).stdout
    assert f"queued retry ({retry['queue']['source']})" in text
    assert f"fallback at claim: {'possible' if fallback else 'no'}" in text
    if seconds_left:
        assert f"claude-cloud paused for 1s until {_utc(until)}" in text
    else:
        assert "backoff expired" in text

    lab.worker.tick()
    if other_project:
        assert len(lab.launched()) == 5
        run.now[0] = until
        lab.worker.tick()
    runner = "cursor-cloud" if fallback and seconds_left else "claude-cloud"
    assert run.rows("SELECT runner, started_at FROM qa_lanes WHERE state = 'running'") == [(runner, run.now[0])]
    assert len(lab.launched()) == 6
    moves = run.rows("SELECT json_extract(detail, '$.stage') FROM job_events WHERE event = 'qa-runner-moved'")
    assert moves == ([("claim",)] if runner == "cursor-cloud" else [])


CLAUDE_ONLY_FACTORY = FACTORY.replace("claude-cloud, cursor-cloud", "claude-cloud").replace(
    "  cursor_cloud: {environment: factory-qa}\n", "",
)
HALF_YAML = """  allocation:
    revision: 1
    weights: [{runner: claude-cloud, weight: 50}, {runner: cursor-cloud, weight: 50}]
"""
DOCKER_YAML = """  local_docker: {environment: factory-qa}
  allocation:
    revision: 1
    weights: [{runner: claude-cloud, weight: 100}]
"""


@pytest.mark.parametrize("text, rule", [
    (_with_qa(CLAUDE_ONLY_FACTORY, HALF_YAML), "qa.allocation.weights[1].runner cursor-cloud is not in qa.runners"),
    (
        _with_qa(CLAUDE_ONLY_FACTORY.replace("[claude-cloud]", "[claude-cloud, local-docker]"), DOCKER_YAML),
        "qa.allocation cannot be combined with local-docker",
    ),
    (_with_qa(CLAUDE_ONLY_FACTORY, "  allocation:\n"), "qa.allocation must be a mapping"),
    (_with_qa(CLAUDE_ONLY_FACTORY, "  allocation: null\n"), "qa.allocation must be a mapping"),
    (_with_qa(CLAUDE_ONLY_FACTORY, "  allocation: []\n"), "qa.allocation must be a mapping"),
], ids=["runner-outside-qa-runners", "with-local-docker", "blank", "null", "list"])
def test_explain_2_invalid_policy_is_explicit(tmp_path: Path, text: str, rule: str) -> None:
    lab = Lab(tmp_path, runners=("claude-cloud",))
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")
    factory = tmp_path / "factory.md"
    factory.write_text(text)
    assert load_factory_md(factory)[0] is None

    result = cli(factory, db, "--format", "json")

    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)
    assert (report["policy"], report["policy_error"]) == ("invalid", "qa-allocation:config")
    assert rule in report["policy_findings"]
    qa = lab.run.thread.base.factory.qa
    assert report["tickets"][0]["prediction"]["primary"] == dispatcher_primary(lab, qa, TICKET) == "claude-cloud"
    text_run = cli(factory, db)
    assert text_run.returncode == 1
    [policy] = [line for line in text_run.stdout.splitlines() if line.startswith("Policy: ")]
    assert policy.startswith("Policy: invalid (qa-allocation:config: ") and rule in policy

    unrelated = tmp_path / "unrelated.md"
    unrelated.write_text(text.replace("gate: block", "gate: sometimes"))
    refused = cli(unrelated, db, "--format", "json")
    assert refused.returncode == 2 and not refused.stdout
    assert "invalid project or routing configuration" in refused.stderr


def test_explain_2_valid_allocation_file_reports_its_revision(tmp_path: Path) -> None:
    db = tmp_path / "snapshot.db"
    save_mix(db)
    factory = tmp_path / "factory.md"
    factory.write_text(_with_qa(FACTORY, HALF_YAML))
    result = cli(factory, db, "--format", "json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert (report["policy"], report["policy_error"], report["policy_findings"]) == ("qa.allocation r1", None, [])


def test_explain_2_latest_unallocated_head_shows_no_earlier_launch(tmp_path: Path) -> None:
    lab, _original = _fallback_lab(tmp_path, hold=True)
    _publish(lab)
    _set_allocation(lab, None)
    run = lab.run
    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)
    assert [job["head"] for job in run.qa_jobs()] == [HEAD_A, HEAD_B]
    qa = run.thread.base.factory.qa

    queued = explain_snapshot(qa, snapshot_with_mix(run.queue.path, tmp_path / "queued.db"), [TICKET])
    lab.tick(4)
    launched = explain_snapshot(qa, snapshot_with_mix(run.queue.path, tmp_path / "launched.db"), [TICKET])

    assert run.rows("SELECT runner FROM qa_lanes WHERE agent_id IS NOT NULL ORDER BY rowid DESC LIMIT 1") == [
        ("claude-cloud",)
    ]
    for report in (queued, launched):
        assert report["tickets"][0]["recorded"] is None
        assert "Ticket 1 recorded: none" in _text(report)


@pytest.mark.parametrize("output", ["text", "json"])
def test_explain_3_malformed_yaml_names_no_private_location(tmp_path: Path, output: str) -> None:
    lab = Lab(tmp_path, runners=("claude-cloud", "cursor-cloud"))
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")
    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY.replace(
        "qa:\n", f"qa:\n  allocation: # qa.allocation\n    revision: 1\n  allocation: {PRIVATE}\n",
    ))

    result = cli(factory, db, "--format", output)

    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.endswith("error: cannot read project or routing configuration\n"), result.stderr
    assert not [value for value in (PRIVATE, "allocation:", str(tmp_path), str(ROOT)) if value in result.stderr]


PRIVATE = "/Users/operator/.ssh/prompt-secret"
HOSTILE_ALLOCATION = (
    f"  allocation:\n    revision: 1\n    weights:\n      - {{runner: claude-cloud, weight: 1, '{PRIVATE}': 1}}\n"
    + "".join(f"      - x{index}\n" for index in range(200))
)
DOC = ROOT / "docs/architecture/qa-routing-explain.md"


def _fingerprint(folder: Path) -> dict[str, str]:
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in folder.rglob("*") if path.is_file()
    }


def _strings(value: object) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set().union(*map(_strings, value.values()), set())
    if isinstance(value, list):
        return set().union(*map(_strings, value), set())
    return set()


def _forbidden(db: Path, tmp_path: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as connection:
        found = {REPO, TICKET, PRIVATE, str(tmp_path), str(Path.home()), ROOT.name}
        for job_id, raw in connection.execute("SELECT id, detail FROM jobs"):
            detail = json.loads(raw or "{}")
            found |= {job_id, detail.get("run_id") or job_id, *_strings(detail.get("live"))}
            assignment = detail.get("assignment") or {}
            found |= {assignment.get("assignment_id") or job_id, assignment.get("policy_version") or job_id}
        for row in connection.execute("SELECT lane_id, run_id, agent_id, agent_url FROM qa_lanes"):
            found |= {value for value in row if value}
    return found - {"ac-1", "demo"}


def _doc_usage() -> tuple[list[str], str]:
    blocks = re.findall(r"```(?:sh|text)\n(.*?)```", DOC.read_text(), re.S)
    [command] = [line for line in blocks[1].splitlines() if "qa_routing_explain.py" in line]
    return shlex.split(command), blocks[2]


def test_explain_3_read_only_bounded_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    lab, _original = _fallback_lab(tmp_path / "lab")
    lab.tick(4)
    _set_allocation(lab, CURSOR_ONLY_R2)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    db = snapshot_with_mix(lab.run.queue.path, snapshot / "snapshot.db")
    shutil.copy(ROOT / "config/routing.yml", snapshot / "routing.yml")
    (snapshot / "factory.md").write_text(_with_qa(FACTORY, "  allocation:\n    revision: 2\n    weights: "
        "[{runner: claude-cloud, weight: 0}, {runner: cursor-cloud, weight: 100}]\n"))
    (snapshot / "hostile.md").write_text(_with_qa(FACTORY, HOSTILE_ALLOCATION))
    with closing(sqlite3.connect(db)) as connection:
        counts = [connection.execute(f"SELECT count(*) FROM {table}").fetchone() for table in ("jobs", "qa_runs", "qa_lanes")]
    forbidden = _forbidden(db, tmp_path)
    before = _fingerprint(snapshot)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("explainer made a live call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    tickets = [arg for number in [TICKET, *map(str, range(1, 20))] for arg in ("--ticket", number)]
    outputs = []
    for factory, code in (("factory.md", 0), ("hostile.md", 1)):
        for output in ("text", "json"):
            argv = ["--factory-md", str(snapshot / factory), "--routing", str(snapshot / "routing.yml"),
                    "--db", str(db), "--repo", REPO, *tickets, "--format", output]
            assert main(argv) == code
            captured = capsys.readouterr()
            assert not captured.err
            outputs.append(captured.out)
    monkeypatch.undo()

    assert _fingerprint(snapshot) == before
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        assert [connection.execute(f"SELECT count(*) FROM {table}").fetchone() for table in ("jobs", "qa_runs", "qa_lanes")] == counts
    assert "Ticket 1 recorded: assigned claude-cloud | actual cursor-cloud | reason launch-usage-limit" in outputs[0]
    hostile = json.loads(outputs[3])
    assert hostile["policy"] == "invalid"
    assert "qa.allocation has an unknown field" in hostile["policy_findings"]
    for out in outputs:
        assert len(out.encode()) <= 4096 and len(out.splitlines()) <= 80, (len(out), out)
        assert not [value for value in forbidden if value in out]

    command, sample = _doc_usage()
    assert command[:2] == ["python3", "scripts/qa_routing_explain.py"]
    usage = subprocess.run(
        [sys.executable, ROOT / command[1], *command[2:]], text=True, capture_output=True, cwd=snapshot,
    )
    assert usage.returncode == 0, usage.stderr
    assert usage.stdout == sample
    assert _fingerprint(snapshot) == before


def test_ordered_fallback_needs_current_order_project_circuit_and_no_lane(tmp_path: Path) -> None:
    lab = _five_reports(tmp_path, None)
    run = lab.run
    comment, (_, body) = list(lab.posted.items())[-1]
    run.post(comment, body)
    run.poll(3)
    qa = run.thread.base.factory.qa
    db = snapshot_with_mix(run.queue.path, tmp_path / "snapshot.db")

    def possible(config: QaConfig) -> bool:
        [entry] = explain_snapshot(config, db, [TICKET], as_of=run.now[0])["tickets"]
        return entry["queue"]["fallback_at_claim"]

    assert possible(qa)
    assert not possible(replace(qa, runners=qa.runners[::-1]))
    assert not possible(replace(qa, runners=qa.runners[:1]))
    assert not possible(replace(qa, shootout=True))
    assert not possible(replace(qa, allocation=CLAUDE_ONLY))
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE qa_runner_failures SET failures = 4")
    assert not possible(qa)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE qa_runner_failures SET failures = 5")
        connection.execute(
            "UPDATE jobs SET detail = json_set(detail, '$.run_id', (SELECT run_id FROM qa_lanes LIMIT 1)) "
            "WHERE action = 'qa' AND state = 'queued'"
        )
    assert not possible(qa)


OTHER = "maxharris1/other"


def _setup_lab(tmp_path: Path, runners: tuple[str, ...], error=None) -> tuple[Lab, float]:
    lab = Lab(tmp_path / "lab", lanes=1, runners=runners)
    lab.evidence[OTHER] = lab.evidence[REPO]
    at = _setup_streak(lab, error=error) if error else _setup_streak(lab)
    return lab, at + CIRCUIT_BACKOFF_SECONDS


def _explained(lab: Lab, tmp_path: Path, jobs: dict[str, str]) -> dict[str, dict | str]:
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / f"snapshot-{len(list(tmp_path.glob('snapshot-*')))}.db")
    qa = lab.run.thread.base.factory.qa
    return {
        repo: explain_snapshot(qa, db, [ticket], as_of=lab.run.now[0], repo=repo)["tickets"][0]["queue"]
        for repo, ticket in jobs.items()
    }


def _held(queue: dict) -> bool:
    return queue["backoff"] == "active" or queue["project_pause"]["state"] == "active"


def _lane_runner(lab: Lab, job: str) -> str | None:
    rows = lab.run.rows("SELECT runner FROM qa_lanes WHERE job_id = ?", job)
    return rows[0][0] if rows else None


def _agree(lab: Lab, tmp_path: Path, jobs: dict[str, tuple[str, str]], at: float) -> dict[str, dict]:
    lab.run.now[0] = at
    queues = _explained(lab, tmp_path, {repo: ticket for repo, (ticket, _) in jobs.items()})
    lab.worker = lab.new_worker()
    lab.worker.tick()
    for repo, (_, job) in jobs.items():
        queue = queues[repo]
        runner = _lane_runner(lab, job)
        if _held(queue) and not queue["fallback_at_claim"]:
            assert runner is None, (repo, queue)
        elif queue["fallback_at_claim"]:
            assert runner == "cursor-cloud", (repo, queue)
        else:
            assert runner == queue["runner"], (repo, queue)
    return queues


def test_setup_pause_explain_matches_worker(tmp_path: Path) -> None:
    lab, until = _setup_lab(tmp_path, ("claude-cloud", "cursor-cloud"))
    a = lab.enqueue(ids=1, ticket="912")
    b = lab.enqueue(ids=1, ticket="911", repo=OTHER)
    queues = _agree(lab, tmp_path, {REPO: ("912", a), OTHER: ("911", b)}, lab.run.now[0])

    project = queues[REPO]["project_pause"]
    assert (queues[REPO]["backoff"], queues[REPO]["fallback_at_claim"]) == ("missing", True)
    assert project["state"] == "active" and project["until"] == _utc(until)
    assert project["cause"] == "environment-unmapped"
    assert (queues[OTHER]["backoff"], queues[OTHER]["project_pause"], queues[OTHER]["fallback_at_claim"]) == (
        "missing", {"state": "missing"}, False,
    )
    assert [lane.repo for lane in lab.fakes["claude-cloud"].launched[-1:]] == [OTHER]
    assert [lane.repo for lane in lab.fakes["cursor-cloud"].launched] == [REPO]
    moves = lab.run.rows(
        "SELECT json_extract(detail, '$.reason'), json_extract(detail, '$.stage') FROM job_events "
        "WHERE job_id = ? AND event = 'qa-runner-moved'", a,
    )
    assert moves == [("circuit-open", "claim")]

    single, until = _setup_lab(tmp_path / "single", ("claude-cloud",))
    job = single.enqueue(ids=1, ticket="912")
    before = _agree(single, tmp_path / "single", {REPO: ("912", job)}, until - 1)[REPO]
    assert before["project_pause"]["state"] == "active" and before["project_pause"]["remaining_seconds"] == 1
    assert "project setup paused for 1s" in _queue_line(before)
    at = _agree(single, tmp_path / "single", {REPO: ("912", job)}, until)[REPO]
    assert at["project_pause"]["state"] == "expired" and at["project_pause"]["remaining_seconds"] == 0
    assert "project setup pause expired" in _queue_line(at)
    assert _lane_runner(single, job) == "claude-cloud"


def _queue_line(queue: dict) -> str:
    return _text({
        "requested": {"source": "defaults", "percent": {}}, "policy": "qa.runners order", "policy_error": None,
        "policy_findings": [], "blocking": "block", "note": "", "runners": [],
        "tickets": [{"prediction": {"primary": None, "fallbacks": []}, "recorded": None, "queue": queue}],
    }).splitlines()[-1]


@pytest.mark.parametrize("case", ["untagged-streak", "shared-ends-first", "project-ends-first"], ids=[
    "untagged-setup-streak", "shared-ends-before-setup-pause", "setup-pause-ends-before-shared",
])
def test_shared_cooldown_still_blocks_healthy_project(tmp_path: Path, case: str) -> None:
    if case == "untagged-streak":
        lab, shared = _setup_lab(tmp_path, ("claude-cloud",), error=lambda: LaunchFailed("timeout"))
        project = None
    else:
        lab, project = _setup_lab(tmp_path, ("claude-cloud",))
        shared = project - 600 if case == "shared-ends-first" else project + 600
        _set_backoff(lab, "claude-cloud", int(shared - lab.run.now[0]))
    a = lab.enqueue(ids=1, ticket="912")
    b = lab.enqueue(ids=1, ticket="911", repo=OTHER)
    jobs = {REPO: ("912", a), OTHER: ("911", b)}

    early = _agree(lab, tmp_path, jobs, min(shared, project or shared) - 1)
    assert early[OTHER]["backoff"] == "active" and early[OTHER]["project_pause"] == {"state": "missing"}
    assert early[REPO]["project_pause"]["state"] == ("missing" if project is None else "active")
    assert lab.launched()[5:] == []
    if case == "project-ends-first":
        late = _agree(lab, tmp_path, jobs, project)
        assert late[REPO]["project_pause"]["state"] == "expired" and late[REPO]["backoff"] == "active"
        assert lab.launched()[5:] == []

    shared_end = _agree(lab, tmp_path, jobs, shared)
    assert shared_end[OTHER]["backoff"] == "expired"
    assert _lane_runner(lab, b) == "claude-cloud"
    if case == "shared-ends-first":
        assert shared_end[REPO]["project_pause"]["state"] == "active"
        assert _lane_runner(lab, a) is None
        _agree(lab, tmp_path, {REPO: ("912", a)}, project)
    assert _lane_runner(lab, a) == "claude-cloud"


def test_setup_pause_old_snapshot_and_missing_observation_unknown(tmp_path: Path) -> None:
    lab, until = _setup_lab(tmp_path, ("claude-cloud", "cursor-cloud"))
    lab.enqueue(ids=1, ticket="912")
    qa = lab.run.thread.base.factory.qa
    now = lab.run.now[0]
    for name, statements in {
        "old": ["ALTER TABLE qa_runner_failures DROP COLUMN setup_failure",
                "ALTER TABLE qa_runner_failures DROP COLUMN paused_until"],
        "dropped": ["DROP TABLE qa_runner_failures"],
        "malformed": ["UPDATE qa_runner_failures SET paused_until = 'x'"],
    }.items():
        db = snapshot_with_mix(lab.run.queue.path, tmp_path / f"{name}.db")
        with closing(sqlite3.connect(db)) as connection, connection:
            for statement in statements:
                connection.execute(statement)
        report = explain_snapshot(qa, db, ["912", "999"], as_of=now)
        queued, absent = report["tickets"]
        assert queued["queue"]["project_pause"] == {"state": "unknown"}, name
        assert queued["queue"]["backoff"] == "missing" and queued["queue"]["fallback_at_claim"] is False
        assert queued["prediction"]["primary"] == "claude-cloud"
        assert absent["queue"] == "not observed"
        assert "| project setup pause unknown |" in _text(report)
        assert explain_snapshot(qa, db, ["912"], as_of=0)["tickets"][0]["queue"] == "unknown"


def test_setup_pause_cancelled_job_not_queued(tmp_path: Path) -> None:
    lab, until = _setup_lab(tmp_path, ("claude-cloud",))
    cancelled = lab.enqueue(ids=1, ticket="912")
    lab.run.queue.cancel(cancelled, "operator")
    fresh = lab.enqueue(ids=1, ticket="913")
    queues = _explained(lab, tmp_path, {REPO: "912"})
    assert queues[REPO] == "not queued"
    queues = _explained(lab, tmp_path, {REPO: "913"})
    assert queues[REPO]["project_pause"]["state"] == "active"

    _agree(lab, tmp_path, {REPO: ("913", fresh)}, until)
    assert _lane_runner(lab, fresh) == "claude-cloud"
    assert _lane_runner(lab, cancelled) is None
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", cancelled) == [("cancelled",)]


def _refused() -> LaunchFailed:
    return claude_cloud._project_setup(
        LaunchFailed(f"workspace trust prompt refused in {PRIVATE}"), claude_cloud.ProjectSetupFailure.WORKSPACE_REFUSED,
    )


def test_setup_pause_reason_redacted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lab, until = _setup_lab(tmp_path, ("claude-cloud", "cursor-cloud"), error=_refused)
    lab.enqueue(ids=1, ticket="912")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    db = snapshot_with_mix(lab.run.queue.path, snapshot / "snapshot.db")
    forged = snapshot_with_mix(lab.run.queue.path, snapshot / "forged.db")
    with closing(sqlite3.connect(forged)) as connection, connection:
        connection.execute("UPDATE qa_runner_failures SET setup_failure = ?", (PRIVATE,))
    (snapshot / "factory.md").write_text(FACTORY)
    forbidden = _forbidden(db, tmp_path) | {"factory-qa", "workspace trust prompt refused", "912"}
    before = _fingerprint(snapshot)

    def run(path: Path, output: str) -> str:
        argv = ["--factory-md", str(snapshot / "factory.md"), "--db", str(path), "--repo", REPO,
                "--ticket", "912", "--as-of", _utc(lab.run.now[0]), "--format", output]
        assert main(argv) == 0
        captured = capsys.readouterr()
        assert not captured.err
        assert not [value for value in forbidden if value in captured.out]
        assert not [word for word in ("bypass", "dangerously", "--trust", "skip-permissions") if word in captured.out]
        return captured.out

    text = run(db, "text")
    assert "(workspace-refused): An operator reviews the workspace trust prompt by hand." in text
    assert "Factory never accepts it automatically. A passing run clears the pause." in text
    project = json.loads(run(db, "json"))["tickets"][0]["queue"]["project_pause"]
    assert (project["state"], project["cause"], project["until"]) == ("active", "workspace-refused", _utc(until))
    assert "reviews the workspace trust prompt by hand" in project["action"]
    assert "(unknown): Check the QA circuit flag" in run(forged, "text")
    assert json.loads(run(forged, "json"))["tickets"][0]["queue"]["project_pause"]["cause"] == "unknown"
    assert _fingerprint(snapshot) == before


def _legacy_outputs(tmp_path: Path) -> dict:
    lab, _ = _fallback_lab(tmp_path)
    lab.tick(4)
    history = snapshot_with_mix(lab.run.queue.path, tmp_path / "history.db")
    db = tmp_path / "snapshot.db"
    save_mix(db)
    factory = tmp_path / "factory.md"
    fallback = _with_qa(FACTORY, """  allocation:
    revision: 2
    weights: [{runner: claude-cloud, weight: 0}, {runner: cursor-cloud, weight: 100}]
""")
    docker = CLAUDE_ONLY_FACTORY.replace("claude-cloud", "local-docker").replace("claude_cloud", "local_docker")
    shootout = _with_qa(FACTORY.replace("gate: block", "gate: report"), "  shootout: true\n")
    results = {}
    for name, config, snapshot, extra in (
        ("ordered", FACTORY, db, []),
        ("weighted", _with_qa(FACTORY, HALF_YAML), db, []),
        ("fallback", fallback, history, []),
        ("fallback-as-of", fallback, history, ["--as-of", _utc(lab.run.now[0])]),
        ("local-docker", docker, db, []),
        ("shootout", shootout, db, []),
    ):
        factory.write_text(config)
        args = ["--factory-md", str(factory), "--db", str(snapshot), "--repo", REPO, "--ticket", TICKET, *extra]
        results[name] = {}
        for output in ("text", "json"):
            with redirect_stdout(StringIO()) as stdout:
                code = main([*args, "--format", output])
            results[name][output] = {"code": code, "stdout": stdout.getvalue()}
    return results


def test_activate_3_explainer_unchanged_without_opt_in(tmp_path: Path) -> None:
    golden = ROOT / "tests/snapshots/qa_routing_explain/unchanged.json"
    assert _legacy_outputs(tmp_path) == json.loads(golden.read_text())


MIX_FACTORY = _with_qa(FACTORY.replace("factory-qa", "full-stack"), """  mix:
    enabled: true
    revision: 1
    environments: {claude-cloud: full-stack, cursor-cloud: full-stack, gemini-cloud: ci}
""")


def _preview_lab(tmp_path: Path, *, refused: bool = False) -> tuple[Harness, Path, Path, Path]:
    factory = tmp_path / "factory.md"
    factory.write_text(MIX_FACTORY)
    config, findings = load_factory_md(factory)
    assert config and config.qa and config.qa.mix, findings
    run = Harness(tmp_path, config.qa)
    inputs = MixSource()(run.thread.base)
    if refused:
        inputs = replace(inputs, now=99999, workers=inputs.workers[:-1])
    run.dispatcher.qa.qa_mix = lambda ticket: inputs
    evidence = tmp_path / "private-evidence.json"
    evidence.write_text(json.dumps({
        "saved_mix": asdict(inputs.saved_mix),
        "readiness": [dict(vars(r), capabilities=dict(r.capabilities)) for r in inputs.readiness],
        "readers": [asdict(r) for r in inputs.readers],
        "workers": [asdict(w) for w in inputs.workers],
        "now": inputs.now,
    }, default=list))
    db = snapshot_with_mix(run.queue.path, tmp_path / "before.db")
    return run, factory, db, evidence


def _dispatch_preview(run: Harness) -> dict:
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    return job


def _preview_outputs(factory: Path, db: Path, evidence: Path) -> tuple[str, dict]:
    before = db.read_bytes()
    args = ("--mix-evidence", str(evidence), "--ticket", "9938842")
    text = cli(factory, db, *args)
    data = cli(factory, db, *args, "--format", "json")
    for result in (text, data):
        assert result.returncode == 0, result.stderr
        assert not result.stderr
        for value in (
            REPO, TICKET, "9938842", evidence.name, "assignment_id", "policy_version", "input_fingerprint",
            "unit", "draw", "qualification", "recorded_at", "hq-", "measured", "99999",
        ):
            assert value not in result.stdout
    assert db.read_bytes() == before
    report = json.loads(data.stdout)
    assert report["blocking"] == "block"
    return text.stdout, report


def test_activate_3_mix_preview_matches_dispatch(tmp_path: Path) -> None:
    run, factory, db, evidence = _preview_lab(tmp_path)
    text, report = _preview_outputs(factory, db, evidence)
    assert "Ticket 1 mix: new | mixed cursor-cloud (model grok-4.7-xhigh, effort high)" in text
    assert "requested claude-cloud 0%, cursor-cloud 100%, gemini-cloud 0%" in text

    job = _dispatch_preview(run)
    stored = job["assignment"]
    inputs = _read_mix_evidence(evidence)
    assert inputs == MixSource()(run.thread.base)
    preview = _mix_preview(run.thread.base.factory.qa, inputs, REPO, TICKET)
    assert preview.assignment_record == stored
    assert job["runner"] == "cursor-cloud"
    assert report["tickets"][0]["mix"] == {
        "new": True, "status": "mixed", "runner": job["runner"],
        "record": {
            "scheme": stored["scheme"], "requested": stored["requested"], "profile": stored["profile"],
            "selected": stored["selected"], "fallbacks": ["claude-cloud"],
        },
    }
    after = snapshot_with_mix(run.queue.path, tmp_path / "after.db")
    existing, updated = _preview_outputs(factory, after, evidence)
    assert "Ticket 1 mix: existing" in existing
    assert [entry["mix"]["new"] for entry in updated["tickets"]] == [False, True]
    for key in ("assignment_id", "policy_version", "unit", "draw", "qualification"):
        assert stored[key] not in text + existing + json.dumps([report, updated])


def test_activate_3_refused_preview_keeps_current_policy_redacted(tmp_path: Path) -> None:
    run, factory, db, evidence = _preview_lab(tmp_path, refused=True)
    text, report = _preview_outputs(factory, db, evidence)
    assert "refused (incompatible_worker, stale_readiness) | current policy ordered claude-cloud" in text
    codes = ["incompatible_worker", "stale_readiness"]
    for entry in report["tickets"]:
        assert entry["mix"] == {
            "new": True, "status": "refused", "codes": codes,
            "current": {"status": "ordered", "runner": "claude-cloud"},
        }
    assert _dispatch_preview(run)["runner"] == "claude-cloud"
    assert run.rows("SELECT error FROM poll_errors") == [("qa-mix:refused:" + ",".join(codes),)]


def test_activate_3_evidence_boundary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, factory, db, evidence = _preview_lab(tmp_path)
    plain = cli(factory, db)
    assert plain.returncode == 0 and "Ticket 1 mix:" not in plain.stdout
    factory.write_text(FACTORY.replace("factory-qa", "full-stack"))
    assert cli(factory, db).stdout == plain.stdout
    args = ("--mix-evidence", str(evidence))
    assert cli(factory, db, *args).returncode == 2
    factory.write_text(MIX_FACTORY)
    old = tmp_path / "old.db"
    save_mix(old)
    _, report = _preview_outputs(factory, old, evidence)
    assert report["tickets"][0]["mix"]["new"] == "unreadable"
    argv = ["--factory-md", str(factory), "--db", str(db), "--repo", REPO, "--ticket", TICKET, *args]
    raw = json.loads(evidence.read_text())
    evidence.unlink()
    for bad in (
        None, PRIVATE, "null", json.dumps(dict(raw, now=float("nan"))), json.dumps(dict(raw, extra=PRIVATE)),
        '{"now": 0, ' + json.dumps(raw)[1:], json.dumps(dict(raw, readers=[dict(raw["readers"][0], extra=PRIVATE)])),
        json.dumps(dict(raw, readiness=[dict(raw["readiness"][0], capabilities=[])])),
        json.dumps(dict(raw, workers=[{"runner": PRIVATE, "profiles": ["ab"]}])),
    ):
        if bad is not None:
            evidence.write_text(bad)
        with pytest.raises(SystemExit) as error:
            main(argv)
        result = capsys.readouterr()
        assert error.value.code == 2 and not result.out
        assert "cannot read mix evidence" in result.err
        assert PRIVATE not in result.err and evidence.name not in result.err


AUDIT_MIX = replace(CURSOR_MIX, shares=(("claude-cloud", 40), ("cursor-cloud", 30), ("gemini-cloud", 30)))


def _audit_preview(lab: Lab, ticket: str, mix: SavedQaMix = AUDIT_MIX, repo: str = REPO) -> EffectivePreview:
    base = lab.run.thread.base
    return _mix_preview(replace(base.factory.qa, mix=MIX), MixSource(mix)(base), repo, ticket)


def _audit_job(
    lab: Lab, ticket: str, actual: str | None = None, *, mix: SavedQaMix = AUDIT_MIX, attempt: int = 1,
    head: str = HEAD_A, repo: str = REPO, event: tuple[str, dict] | None = None,
) -> str:
    preview = _audit_preview(lab, ticket, mix, repo)
    assert preview.status == "mixed", preview.refusals
    job = _enqueue_assigned(lab, ticket, preview.runner, attempt=attempt, head=head)
    with lab.run.queue.connect() as conn:
        conn.execute(
            "UPDATE jobs SET repo = ?, detail = json_set(detail, '$.assignment', json(?)), state = ? WHERE id = ?",
            (repo, json.dumps(preview.assignment_record), "done" if actual else "queued", job),
        )
        if actual:
            conn.execute(
                "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, "
                "base_commit, runner, agent_id, state, attempt, started_at) "
                "SELECT ?, json_extract(detail, '$.run_id'), id, 0, 'head', 1, '[]', head, ?, ?, ?, 'reported', 1, "
                "created_at FROM jobs WHERE id = ?", (f"lane-{job}", HEAD_A, actual, f"agent-{job}", job),
            )
        if event:
            conn.execute(
                "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at) "
                "SELECT id, repo, ticket_id, action, recipient, ?, ?, created_at FROM jobs WHERE id = ?",
                (event[0], json.dumps(event[1]), job),
            )
    return job


def test_activate_3_audit_counts_each_ticket_once_against_actual_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    lab = Lab(tmp_path / "lab", gate="block", runners=("claude-cloud", "cursor-cloud"))
    tickets = [str(n) for n in range(40811, 40817)]
    candidate = _audit_preview(lab, tickets[0]).candidate
    expected = preview_distribution(candidate, [(REPO, ticket) for ticket in tickets])
    _audit_job(lab, "40811", "gemini-trial")
    _audit_job(lab, "40812", "claude-cloud")
    _audit_job(lab, "40812", "claude-cloud", attempt=2)
    _audit_job(lab, "40812", "claude-cloud")
    _audit_job(lab, "40812", "cursor-cloud", head=HEAD_B,
               event=("qa-runner-moved", {"to": "cursor-cloud", "reason": "launch-usage-limit"}))
    _audit_job(lab, "40813", "cursor-cloud")
    _audit_job(lab, "40814", "claude-cloud")
    _audit_job(lab, "40815", event=("qa-unserved", {"reason": "capacity"}))
    _audit_job(lab, "40816")
    _audit_job(lab, "40811", PRIVATE, mix=replace(AUDIT_MIX, version=2))
    _audit_job(lab, "40817", "claude-cloud", repo=OTHER)
    spilled = _audit_job(lab, "40818")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    db = snapshot_with_mix(lab.run.queue.path, snapshot / "snapshot.db")
    factory = snapshot / "factory.md"
    factory.write_text(FACTORY)
    forbidden = _forbidden(db, tmp_path) | set(tickets) | {REPO.upper(), OTHER, "40817", "40818"}
    with closing(sqlite3.connect(db)) as conn, conn:
        for job, raw in conn.execute("SELECT id, detail FROM jobs WHERE action = 'qa'"):
            record = json.loads(raw)["assignment"]
            forbidden.update((record["draw"], record["unit"], record["policy_version"].split(":")[-1]))
            if job == spilled:
                job_detail.write(snapshot, job, {"assignment": record})
        conn.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps({"spilled": ["assignment"]}), spilled))
    spill = snapshot / job_detail.DIRECTORY / f"{spilled}.json"
    before = _fingerprint(snapshot)
    os.utime(spill, (1, 1))

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("audit must use only inline snapshot data")

    for fn in ("load", "load_row", "_spilled"):
        monkeypatch.setattr(job_detail, fn, refuse)
    monkeypatch.setattr(qa_cloud, "reconcile_assignments", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    argv = ["--factory-md", str(factory), "--db", str(db), "--repo", REPO.upper(), "--ticket", tickets[0], "--audit"]
    outputs = []
    for fmt in ("text", "json"):
        assert main([*argv, "--format", fmt]) == 0
        out, err = capsys.readouterr()
        assert not err and len(out.encode()) <= 4096 and len(out.splitlines()) <= 80
        assert not [value for value in forbidden if value in out]
        outputs.append(out)
    assert spill.stat().st_atime == 1
    assert _fingerprint(snapshot) == before
    audit = json.loads(outputs[1])["audit"]
    first, second = audit["policies"]
    assert audit["unreadable"] == 1 and audit["more_policies"] == 0
    assert {r["provider"]: r["assigned"]["count"] for r in first["runners"]} == dict(expected.counts)
    assert first == {
        "label": "s1 r1", "tickets": 6, "moved": 1, "unserved": 1, "unreconciled": 1, "unreadable": 0,
        "not_observed": {"count": 2, "percent": 33},
        "runners": [
            {"provider": "claude-cloud", "requested": 40, "assigned": {"count": 3, "percent": 50},
             "actual": {"count": 1, "percent": 17}},
            {"provider": "cursor-cloud", "requested": 30, "assigned": {"count": 2, "percent": 33},
             "actual": {"count": 2, "percent": 33}},
            {"provider": "gemini-cloud", "requested": 30, "assigned": {"count": 1, "percent": 17},
             "actual": {"count": 1, "percent": 17}},
        ],
    }
    assert second["tickets"] == second["unreadable"] == 1
    assert second["not_observed"] == {"count": 1, "percent": 100}
    assert outputs[0].endswith("""Audit s1 r1: 6 tickets | moved 1 | unserved 1 | unreconciled 1 | unreadable 0
  claude-cloud: requested 40% | assigned 3 (50%) | actual 1 (17%)
  cursor-cloud: requested 30% | assigned 2 (33%) | actual 2 (33%)
  gemini-cloud: requested 30% | assigned 1 (17%) | actual 1 (17%)
  not observed: actual 2 (33%)
Audit s2 r1: 1 ticket | moved 0 | unserved 0 | unreconciled 0 | unreadable 1
  claude-cloud: requested 40% | assigned 0 (0%) | actual 0 (0%)
  cursor-cloud: requested 30% | assigned 1 (100%) | actual 0 (0%)
  gemini-cloud: requested 30% | assigned 0 (0%) | actual 0 (0%)
  not observed: actual 1 (100%)
Audit unreadable QA jobs: 1
""")


def test_audit_separates_same_label_and_bounds_policy_history(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", runners=("claude-cloud", "cursor-cloud"))
    _audit_job(lab, "40812", "claude-cloud")
    conflict = _audit_job(lab, "40812", "cursor-cloud")
    _audit_job(lab, "40812", "cursor-cloud", mix=CURSOR_MIX)
    for version in range(2, 6):
        _audit_job(lab, "40812", mix=replace(AUDIT_MIX, version=version))
    malformed = _audit_job(lab, "40813")
    secondary = _audit_job(lab, "40814")
    lab.enqueue(ticket="40815")
    invalid = lab.enqueue(ticket="40816")
    missing_version = _audit_job(lab, "40817")
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")
    with closing(sqlite3.connect(db)) as conn, conn:
        cursor = _audit_preview(lab, "40813").assignment_record
        conn.execute(
            "UPDATE jobs SET detail = json_set(detail, '$.assignment.selected', json(?), "
            "'$.assignment.profile', json(?)) WHERE id = ?",
            (json.dumps(cursor["selected"]), json.dumps(cursor["profile"]), conflict),
        )
        conn.execute("UPDATE jobs SET detail = json_remove(detail, '$.assignment.draw') WHERE id = ?", (malformed,))
        conn.execute("UPDATE jobs SET detail = json_set(detail, '$.arm', 'secondary') WHERE id = ?", (secondary,))
        conn.execute("UPDATE jobs SET detail = '[]' WHERE id = ?", (invalid,))
        conn.execute("UPDATE jobs SET detail = json_remove(detail, '$.assignment.policy_version') WHERE id = ?",
                     (missing_version,))
    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY)
    result = cli(factory, db, "--audit", "--format", "json")
    assert result.returncode == 0, result.stderr
    audit = json.loads(result.stdout)["audit"]
    assert audit["unreadable"] == 3 and audit["more_policies"] == 1
    assert [p["label"] for p in audit["policies"]] == ["s1 r1", "s1 r1 (policy 2)", "s2 r1", "s3 r1", "s4 r1"]
    first, second = audit["policies"][:2]
    assert first["tickets"] == first["unreadable"] == first["moved"] == 1
    assert first["runners"][0]["assigned"]["count"] == 1
    assert second["runners"][1]["requested"] == 100
    assert len(result.stdout.encode()) <= 4096


MIX_DOC = ROOT / "docs/architecture/qa-mixed-policy.md"


def _mix_doc_samples() -> dict[str, str]:
    samples = re.findall(r"```(yaml|json|sh|text|python)\n(.*?)```", MIX_DOC.read_text(), re.S)
    assert sorted(kind for kind, _ in samples) == ["json", "python", "sh", "text", "yaml"]
    return dict(samples)


def _production_trees() -> list[tuple[Path, ast.Module]]:
    paths = [*sorted((ROOT / "lib").rglob("*.py")), *sorted((ROOT / "scripts").rglob("*.py")), ROOT / "bin/orch"]
    return [(path.relative_to(ROOT), ast.parse(path.read_text())) for path in paths]


def test_activate_3_no_live_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    shipped, _ = load_factory_md(ROOT / "factory.md")
    assert shipped and shipped.qa and shipped.qa.mix is None

    coordinators, assignments = [], []
    for path, tree in _production_trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "QaCoordinator":
                coordinators.append((str(path), sorted(k.arg for k in node.keywords)))
            targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
            assignments += [(str(path), ast.unparse(t)) for t in targets
                            if isinstance(t, ast.Attribute) and t.attr == "qa_mix"]
    assert coordinators == [
        ("lib/dispatch/core.py", ["connect", "port", "qa_diff", "qa_feature_map", "qa_targets", "queue"]),
    ]
    assert assignments == [("lib/dispatch/qa.py", "self.qa_mix")]

    lab = Lab(tmp_path / "lab", gate="block", runners=("claude-cloud", "cursor-cloud"))
    assert lab.run.dispatcher.qa.qa_mix is None
    _audit_job(lab, "40811", "claude-cloud")
    samples = _mix_doc_samples()
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    saved = json.loads(samples["json"])["saved_mix"]
    shares = dict(saved["shares"])
    snapshot_with_mix(lab.run.queue.path, snapshot / "snapshot.db", tuple(
        (p["harness"], p["model"], p["effort"], shares[p["provider"]]) for p in saved["profiles"]
    ), journal_mode="WAL")
    with closing(sqlite3.connect(snapshot / "snapshot.db")) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert sorted(path.name for path in snapshot.iterdir()) == ["snapshot.db"]
    (snapshot / "factory.md").write_text(f"---\n{samples['yaml']}---\n")
    (snapshot / "mix-evidence.json").write_text(samples["json"])
    (snapshot / "saved_mix.py").write_text(samples["python"])
    read = subprocess.run(
        [sys.executable, "saved_mix.py"], cwd=snapshot, text=True, capture_output=True, check=True,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert json.loads(read.stdout) == saved
    (snapshot / "saved_mix.py").unlink()
    assert sorted(path.name for path in snapshot.iterdir()) == ["factory.md", "mix-evidence.json", "snapshot.db"]
    command = shlex.split(samples["sh"])
    assert command[:2] == ["python3", "scripts/qa_routing_explain.py"]
    with closing(sqlite3.connect(snapshot / "snapshot.db")) as connection:
        counts = [connection.execute(f"SELECT count(*) FROM {t}").fetchone() for t in ("jobs", "qa_runs", "qa_lanes")]
    before = _fingerprint(snapshot)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("explainer made a live call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(routing_settings, "change", refuse)
    monkeypatch.chdir(snapshot)
    outputs = []
    for output in ("text", "json"):
        assert main([*command[2:], "--format", output]) == 0
        captured = capsys.readouterr()
        assert not captured.err
        outputs.append(captured.out)
    fixtures = tmp_path / "fixtures" / "factory.md"
    fixtures.parent.mkdir()
    loads_fixtures = samples["yaml"].replace("  profile: none\n", "  profile: none\n  fixtures: {load: echo}\n")
    fixtures.write_text(f"---\n{loads_fixtures}---\n")
    assert main([*command[2:], "--factory-md", str(fixtures)]) == 0
    assert "mix: new | refused (incomplete_capabilities)" in capsys.readouterr().out
    evidence = json.loads(samples["json"])
    for age, expected in ((3600, "mix: new | mixed gemini-trial"), (3601, "mix: new | refused (stale_readiness)")):
        evidence["now"] = 1800000000 + age
        aged = tmp_path / "fixtures" / f"evidence-{age}.json"
        aged.write_text(json.dumps(evidence))
        assert main([*command[2:], "--mix-evidence", str(aged)]) == 0
        assert expected in capsys.readouterr().out
    monkeypatch.undo()

    assert samples["text"] in outputs[0]
    assert "Audit s1 r1: 1 ticket" in outputs[0]
    report = json.loads(outputs[1])
    assert report["tickets"][0]["mix"]["status"] == "mixed"
    assert report["audit"]["policies"][0]["tickets"] == 1
    assert _fingerprint(snapshot) == before
    with closing(sqlite3.connect(f"{(snapshot / 'snapshot.db').as_uri()}?mode=ro", uri=True)) as connection:
        assert [connection.execute(f"SELECT count(*) FROM {t}").fetchone() for t in ("jobs", "qa_runs", "qa_lanes")] == counts

    tree = ast.parse((ROOT / "scripts/qa_routing_explain.py").read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert {name for name in imported if name.startswith("lib")} == {
        "lib", "lib.dispatch.qa", "lib.factory_md", "lib.load", "lib.qa_cloud", "lib.qa_lane_diagnosis",
        "lib.qa_mixed_policy", "lib.qa_runner_policy", "lib.qa_runners.claude_cloud", "lib.role_router",
        "lib.routing_settings",
    }
    assert not [name for name in imported if name.split(".")[0] in {"socket", "subprocess", "urllib", "http", "requests"}]
    [settings] = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "lib.routing_settings"]
    assert [alias.name for alias in settings.names] == ["live_routing"]


def test_activate_3_mixed_policy_doc_lists_every_refusal_code() -> None:
    tree = ast.parse((ROOT / "lib/qa_mixed_policy.py").read_text())
    codes = {
        node.args[0].value for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "PolicyRefusal"
    }
    [table] = re.findall(r"emits these refusal codes\.\n\n(.*?)\n\n", MIX_DOC.read_text(), re.S)
    documented = re.findall(r"^\| `([a-z_]+)` \|", table, re.M)
    assert len(documented) == len(set(documented))
    assert set(documented) == codes
