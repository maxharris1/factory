import hashlib
import json
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import job_detail, routing_settings
from lib.factory_md import QaAllocation, QaConfig, load_factory_md
from lib.handoff import parse_comment
from lib.role_router import load_routing_yml
from scripts.qa_routing_explain import _text, explain, main
from tests.qa_support import HEAD_A, HEAD_B, REPO, TICKET, Harness, ready, scenarios, verdict
from tests.test_dispatch_qa import CLAUDE_ONLY, CURSOR_ONLY_R2, _fallback_lab, _publish, _set_allocation
from tests.test_qa_cloud import Lab, _audit, _enqueue_assigned, _ready_thread, _set_backoff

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


def save_mix(db: Path) -> None:
    routing, findings = load_routing_yml()
    assert routing, findings
    shares = {
        name: {"difficulty": "any", "build": 25, "review": 25}
        for name in ("claude", "codex", "cursor", "gemini")
    }
    pool = []
    for name, model, percent in (
        ("cursor", "grok-4.7-xhigh", 40),
        ("claude", "claude-opus-5-5", 30),
        ("gemini", "gemini-4-neon", 30),
    ):
        shares[name]["qa"] = percent
        pool.append({"harness": name, "model": model, "effort": "medium"})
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


def snapshot_with_mix(source: Path, db: Path) -> Path:
    with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(db)) as copy:
        live.backup(copy)
    save_mix(db)
    with closing(sqlite3.connect(db)) as copy:
        copy.execute("PRAGMA journal_mode = DELETE")
    return db


def explain_snapshot(qa: QaConfig | None, db: Path, tickets: list[str], *, as_of: float | None = None) -> dict:
    routing, findings = load_routing_yml()
    assert routing, findings
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        return explain(qa, routing, connection, REPO, tickets, as_of=as_of)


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
        "remaining_seconds": seconds_left, "until": _utc(until),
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
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(folder.iterdir())}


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
