import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from lib import routing_settings
from lib.factory_md import load_factory_md
from lib.role_router import load_routing_yml
from tests.qa_support import REPO, TICKET, Harness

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
