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
from pathlib import Path

import pytest

from lib import routing_settings
from lib.factory_md import QaAllocation, QaConfig, load_factory_md
from lib.role_router import load_routing_yml
from scripts.qa_routing_explain import _text, explain, main
from tests.qa_support import HEAD_A, HEAD_B, REPO, TICKET, Harness, ready, scenarios, verdict
from tests.test_dispatch_qa import CURSOR_ONLY_R2, _fallback_lab, _publish, _set_allocation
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


def _with_qa(text: str, extra: str) -> str:
    return text.removesuffix("---\n") + extra + "---\n"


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
