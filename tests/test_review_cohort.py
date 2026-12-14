from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from copy import deepcopy
from dataclasses import replace

import pytest

from lib.epoch import read
from lib.eval_review_inputs import Challenger
from lib.experiment_spec import SampleRule, parse_experiment_spec
from lib.review_cohort import freeze_review_cohort
from tests.test_experiment_spec import _valid_mapping

PROJECT = "maxharris1/factory"
SPEC = parse_experiment_spec(_valid_mapping(mode="replay"))
CHALLENGERS = {"claude": Challenger("claude-opus"), "codex": Challenger("gpt-5")}
BEFORE = "2026-12-01T11:59:00Z"
START = "2026-12-01T12:00:00Z"
AFTER = "2026-12-01T12:01:00Z"


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True)


@pytest.fixture
def recorded(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-q")
    _git(checkout, "remote", "add", "origin", f"https://github.com/{PROJECT}.git")
    _git(checkout, "config", "user.name", "Fixture")
    _git(checkout, "config", "user.email", "fixture@example.org")

    def commit(text):
        (checkout / "price").write_text(text + "\n")
        _git(checkout, "add", "price")
        _git(checkout, "commit", "-qm", text)
        return _git(checkout, "rev-parse", "HEAD").strip()

    base, ready, head, repair = map(commit, ["base", "stale", "reviewed", "repair"])
    records = []
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo, ticket_id, action, created_at, head,
                               attempt, recipient, detail);
            CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, recorded_at, harness, model);
            CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, harness);
        """)
        for ticket in ("7", "8", "9"):
            for action, at, revision, attempt in [
                ("build", read(BEFORE) - 1, None, 1), ("build", read(BEFORE), None, 2),
                ("review", read(START), head, 1), ("review", read(AFTER), repair, 2),
            ]:
                job = f"{ticket}-{action}-{attempt}"
                detail = {"ticket_type": "feature"} if action == "build" else {"risk": "low", "round": "1/2"}
                db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, 'claude', ?)",
                           (job, PROJECT, ticket, action, at, revision, attempt, json.dumps(detail)))
                harness = "gemini" if action == "build" else "codex"
                db.execute("INSERT INTO job_exposure VALUES (?, ?, ?, ?)", (job, at, harness, f"{harness}-original"))
            records.append({
                "work": f"{PROJECT}#{ticket}", "opted_in": True, "private": False,
                "initiative_id": "billing" if ticket != "9" else "cart",
                "requirements": {"ticket": f"Price item {ticket}", "criteria": ["Add tax"], "recorded_at": BEFORE},
                "events": [
                    {"kind": "ready", "head": ready, "recorded_at": BEFORE},
                    {"kind": "proof", "head": ready, "recorded_at": BEFORE, "text": "stale proof"},
                    {"kind": "diff", "head": head, "base": base, "recorded_at": BEFORE, "text": "untrusted"},
                    {"kind": "proof", "head": head, "recorded_at": BEFORE, "text": "pytest"},
                    {"kind": "check", "head": head, "recorded_at": START, "text": "green"},
                    {"kind": "review-start", "head": head, "base": base, "recorded_at": START},
                ],
            })
    return records


def _freeze(root, records, *, spec=SPEC, challengers=CHALLENGERS, **kwargs):
    history = root / "history.jsonl"
    history.write_text("".join(json.dumps(row) + "\n" for row in records))
    return freeze_review_cohort(
        spec, project=PROJECT, db=root / "snapshot.db", history=history, checkout=root / "checkout",
        challengers=challengers, **kwargs,
    )


def test_claude_and_codex_get_byte_identical_payloads(tmp_path, recorded):
    sample = _freeze(tmp_path, recorded)
    assert not sample.excluded
    assert len(sample.cases) == 3
    checkout = tmp_path / "checkout"
    base = _git(checkout, "rev-parse", "HEAD~3").strip()
    head = _git(checkout, "rev-parse", "HEAD~1").strip()
    expected = _git(checkout, "diff", "--full-index", base, head)
    tickets = set()
    for case in sample.cases:
        assert case.as_of == START
        claude, codex = case.challengers
        assert (claude.harness, codex.harness) == ("claude", "codex")
        assert claude.status == codex.status == "eligible"
        assert claude.payload.encode() == codex.payload.encode()
        assert case.input_sha256 == hashlib.sha256(claude.payload.encode()).hexdigest()
        payload = json.loads(claude.payload)
        tickets.add(payload.pop("ticket"))
        assert payload == {
            "criteria": ["Add tax"], "base": base, "head": head, "diff": expected,
            "evidence": [{"kind": "proof", "text": "pytest"}, {"kind": "check", "text": "green"}],
        }
    assert tickets == {"Price item 7", "Price item 8", "Price item 9"}


def test_later_events_verdicts_models_and_labels_change_nothing(tmp_path, recorded):
    original = _freeze(tmp_path, recorded)
    changed = deepcopy(recorded)
    repair = _git(tmp_path / "checkout", "rev-parse", "HEAD").strip()
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("UPDATE job_exposure SET model = 'different-model'")
        db.execute("INSERT INTO jobs VALUES ('fix', ?, '7', 'fix', ?, ?, 1, 'codex', '{}')",
                   (PROJECT, read(AFTER), repair))
        db.execute("INSERT INTO job_exposure VALUES ('fix', ?, 'codex', 'gpt-5')", (read(AFTER),))
    for row in changed:
        row.update(labels=["private answer"], verdict="APPROVE", reviewer_model="original-model")
        start = row["events"][-1]
        start.update(model="private-model", actor="original-reviewer")
        row["events"].extend([
            {"kind": "verdict", "recorded_at": START, "text": "REQUEST_CHANGES"},
            {"kind": "answer-key", "recorded_at": BEFORE, "text": "rounding"},
            dict(start, recorded_at=AFTER, head=repair),
            dict(start, kind="proof", recorded_at=AFTER, text="late", contaminated=True),
            dict(start, kind="check", round=2, text="repair passed"),
        ])
    challengers = {"claude": Challenger("claude-sonnet"), "codex": Challenger("gpt-5.5")}
    assert _freeze(tmp_path, changed, challengers=challengers) == original
    assert _freeze(tmp_path, changed + recorded) == original
    retry_window = _freeze(tmp_path, changed, since=AFTER)
    assert not retry_window.cases and not retry_window.excluded


def test_reordered_or_replayed_history_keeps_digests(tmp_path, recorded):
    spec = replace(SPEC, sample_rule=SampleRule(0.5, salt="seed"))
    original = _freeze(tmp_path, recorded, spec=spec)
    tickets = {json.loads(case.challengers[0].payload)["ticket"] for case in original.cases}
    assert tickets == {"Price item 7", "Price item 8"}
    assert [item.reason for item in original.excluded] == ["not_sampled"]
    shuffled = deepcopy(recorded[::-1])
    for row in shuffled:
        row["events"] = row["events"][::-1] * 2
    assert _freeze(tmp_path, shuffled + recorded + shuffled, spec=spec) == original


def test_conflicting_replays_and_missing_history_are_explicit(tmp_path, recorded):
    conflict = deepcopy(recorded[0])
    conflict["requirements"]["ticket"] = "Another task"
    rows = [recorded[0], conflict, recorded[1]]
    sample = _freeze(tmp_path, rows)
    assert sample == _freeze(tmp_path, rows[::-1])
    assert sorted(e.reason for e in sample.excluded) == ["ambiguous-revision", "missing-history"]
    assert len(sample.cases) == 1


def test_ambiguous_heads_and_late_exposure_cannot_supply_missing_facts(tmp_path, recorded):
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("UPDATE jobs SET created_at = ? WHERE id = '7-review-2'", (read(START),))
        db.execute("UPDATE job_exposure SET recorded_at = ? WHERE job_id = '8-build-1'", (read(AFTER),))
    recorded[2]["events"][-1]["head"] = "f" * 40
    sample = _freeze(tmp_path, recorded)
    assert not sample.cases
    assert sorted(e.reason for e in sample.excluded) == [
        "ambiguous-exposure", "ambiguous-revision", "ambiguous-revision",
    ]


def test_only_a_matching_checkout_with_both_commits_can_supply_the_diff(tmp_path, recorded):
    recorded[0]["events"][-1]["base"] = "a" * 40
    sample = _freeze(tmp_path, recorded)
    assert [item.reason for item in sample.excluded] == ["missing-history"]
    _git(tmp_path / "checkout", "remote", "set-url", "origin", "https://github.com/acme/other.git")
    with pytest.raises(ValueError, match="checkout"):
        _freeze(tmp_path, recorded)


def test_unblinded_or_undated_inputs_do_not_reach_reviewers(tmp_path, recorded):
    recorded[0]["events"][0]["actor"] = "Alice"
    recorded[0]["events"][3]["text"] = "Tests run by Alice"
    recorded[1]["events"][-1]["contaminated"] = True
    recorded[2]["events"][3]["recorded_at"] = "2026-12-01T11:59:00"
    sample = _freeze(tmp_path, recorded)
    assert sorted(item.reason for item in sample.excluded) == [
        "contaminated-input", "contaminated-input", "invalid-timestamp",
    ]
    assert not sample.cases
