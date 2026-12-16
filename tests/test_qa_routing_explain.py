import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from lib import routing_settings
from lib.factory_md import QaAllocation, QaConfig, QaRunner, load_factory_md
from lib.role_router import load_routing_yml
from scripts import qa_routing_explain
from scripts.qa_routing_explain import _text, explain
from tests.qa_support import REPO, TICKET, Harness
from tests.test_dispatch_qa import CURSOR_ONLY_R2, _fallback_lab, _set_allocation
from tests.test_qa_cloud import Lab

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


def explain_snapshot(qa: QaConfig | None, db: Path, tickets: list[str]) -> dict:
    routing, findings = load_routing_yml()
    assert routing, findings
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        return explain(qa, routing, connection, REPO, tickets)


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


@pytest.mark.parametrize("runners, allocation", [
    (("claude-cloud",), HALF),
    (("claude-cloud", "local-docker"), QaAllocation(1, (("claude-cloud", 100),))),
], ids=["runner-outside-qa-runners", "with-local-docker"])
def test_explain_2_invalid_policy_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runners: tuple[str, ...], allocation: QaAllocation,
) -> None:
    lab = Lab(tmp_path, runners=("claude-cloud",))
    configured = (*lab.run.thread.base.factory.qa.runners, QaRunner("local-docker", "full-stack"))
    qa = replace(
        lab.run.thread.base.factory.qa,
        runners=tuple(runner for runner in configured if runner.name in runners), allocation=allocation,
    )
    db = snapshot_with_mix(lab.run.queue.path, tmp_path / "snapshot.db")

    report = explain_snapshot(qa, db, [TICKET])

    assert (report["policy"], report["policy_error"]) == ("invalid", "qa-allocation:ValueError")
    assert report["tickets"][0]["prediction"]["primary"] == dispatcher_primary(lab, qa, TICKET) == "claude-cloud"
    assert "Policy: invalid (qa-allocation:ValueError)" in _text(report)

    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY)
    config, _ = load_factory_md(factory)
    monkeypatch.setattr(qa_routing_explain, "load_factory_md", lambda path: (replace(config, qa=qa), []))
    assert qa_routing_explain.main([
        "--factory-md", str(factory), "--db", str(db), "--repo", REPO, "--ticket", TICKET,
    ]) == 1
