from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from lib.experiment_spec import AssignmentSubject

from lib.epoch import read
from lib.eval_review_inputs import Challenger
from lib.experiment_spec import SampleRule, parse_experiment_spec
from lib.review_cohort import EvidencePin, freeze_review_cohort, select_pilot_cohort
from tests.test_experiment_spec import _valid_mapping

ROOT = Path(__file__).resolve().parent.parent

PROJECT = "maxharris1/factory"
SPEC = parse_experiment_spec(_valid_mapping(mode="replay"))
CHALLENGERS = {"claude": Challenger("claude-opus"), "codex": Challenger("gpt-5")}
BEFORE = "2026-12-01T11:59:00Z"
START = "2026-12-01T12:00:00Z"
AFTER = "2026-12-01T12:01:00Z"


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True)


def _add_jobs(db, ticket, head, repair, *, builder="gemini", risk="low", ticket_type="feature"):
    for action, at, revision, attempt in [
        ("build", read(BEFORE) - 1, None, 1), ("build", read(BEFORE), None, 2),
        ("review", read(START), head, 1), ("review", read(AFTER), repair, 2),
    ]:
        job = f"{ticket}-{action}-{attempt}"
        detail = {"ticket_type": ticket_type} if action == "build" else {"risk": risk, "round": "1/2"}
        db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, 'claude', ?)",
                   (job, PROJECT, ticket, action, at, revision, attempt, json.dumps(detail)))
        harness = builder if action == "build" else "codex"
        if harness:
            db.execute("INSERT INTO job_exposure VALUES (?, ?, ?, ?)", (job, at, harness, f"{harness}-original"))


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
            _add_jobs(db, ticket, head, repair)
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


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _select(root, records, *, spec=SPEC, **kwargs):
    history = root / "history.jsonl"
    history.write_text("".join(json.dumps(row) + "\n" for row in records))
    return select_pilot_cohort(
        spec, project=PROJECT, db=root / "snapshot.db", history=history, checkout=root / "checkout",
        challengers=CHALLENGERS, **kwargs,
    )


def _work(record, ticket, **changes):
    row = deepcopy(record)
    row.update({"work": f"{PROJECT}#{ticket}", "initiative_id": f"initiative-{ticket}", **changes})
    return row


def test_cli_selects_opted_in_low_risk_gemini_features_and_counts_every_exclusion(tmp_path, recorded):
    checkout = tmp_path / "checkout"
    head, repair = _git(checkout, "rev-parse", "HEAD~1").strip(), _git(checkout, "rev-parse", "HEAD").strip()
    template = recorded[2]
    url = deepcopy(template["requirements"])
    url["criteria"] = ["Match https://pricing.internal.example.com/rules"]
    moved = deepcopy(template["events"])
    moved[-1]["head"] = repair
    rows = [*recorded, *(_work(template, ticket, **changes) for ticket, changes in [
        ("11", {"opted_in": False}), ("12", {"private": True}), ("13", {"requirements": url}),
        ("14", {"initiative_id": "calibration"}), ("15", {"initiative_id": None}), ("16", {}),
        ("17", {}), ("18", {}), ("19", {}), ("20", {"events": moved}),
    ])]
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        for ticket in ("10", "11", "12", "13", "14", "15", "20"):
            _add_jobs(db, ticket, head, repair)
        _add_jobs(db, "16", head, repair, builder=None)
        _add_jobs(db, "17", head, repair, ticket_type="bug-fix")
        _add_jobs(db, "18", head, repair, risk="high")
        _add_jobs(db, "19", head, repair, builder="codex")
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    (tmp_path / "spec.json").write_text(json.dumps(_valid_mapping(mode="replay")))
    (tmp_path / "calibration.json").write_text(json.dumps([
        {"repo": PROJECT, "ticket_id": "99", "initiative_id": "calibration"},
        {"repo": PROJECT, "ticket_id": "15"},
    ]))
    def untouched():
        snapshot = hashlib.sha256((tmp_path / "snapshot.db").read_bytes()).hexdigest()
        return snapshot, _git(checkout, "status", "--porcelain")

    before = untouched()

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "review_cohort.py"), "--project", PROJECT,
         "--db", str(tmp_path / "snapshot.db"), "--history", str(tmp_path / "history.jsonl"),
         "--checkout", str(checkout), "--spec", str(tmp_path / "spec.json"),
         "--calibration", str(tmp_path / "calibration.json"),
         "--challenger", "claude=claude-opus", "--challenger", "codex=gpt-5", "--pins", str(tmp_path / "pins.jsonl")],
        capture_output=True, text=True, check=True, cwd=tmp_path,
    )
    report = json.loads(result.stdout)
    assert (report["candidates"], report["eligible"], report["excluded"]) == (14, 2, 12)
    assert report["by_reason"] == {
        "ambiguous-exposure": 1, "ambiguous-revision": 1, "builder-not-eligible": 1, "calibration": 2,
        "missing-history": 1, "not_opted_in": 1, "risk-not-eligible": 1, "sensitive-input": 2,
        "sibling-allocation": 1, "type-not-eligible": 1,
    }
    assert report["by_category"] == {
        "missing-history": 1, "ambiguous-revision": 1, "ambiguous-exposure": 1, "opt-out": 1,
        "sensitive-input": 2, "calibration-overlap": 2, "sibling-allocation": 1, "not-sampled": 0,
        "not-eligible": 3,
    }
    pins = [json.loads(line) for line in (tmp_path / "pins.jsonl").read_text().splitlines()]
    assert sorted(pin["allocation_key"] for pin in pins) == ["initiative:billing", "initiative:cart"]
    assert [case["case_id"] for case in report["cases"]] == [pin["case_id"] for pin in pins]
    assert all(case["challengers"] == {"claude": "eligible", "codex": "eligible"} for case in report["cases"])
    assert untouched() == before


def test_case_pins_work_boundary_requirements_base_head_diff_and_dated_proof(tmp_path, recorded):
    checkout = tmp_path / "checkout"
    base, head = _git(checkout, "rev-parse", "HEAD~3").strip(), _git(checkout, "rev-parse", "HEAD~1").strip()
    cohort = _select(tmp_path, recorded)
    pin = next(pin for pin in cohort.pins if pin.allocation_key == "initiative:cart")
    case = next(case for case in cohort.sample.cases if case.case_id == pin.case_id)
    assert (pin.work, pin.requirements_id, pin.boundary, case.as_of) == (f"{PROJECT}#9", f"{PROJECT}#9", START, START)
    assert pin.requirements_recorded_at == BEFORE
    assert pin.requirements_sha256 == _sha('{"criteria":["Add tax"],"ticket":"Price item 9"}')
    assert (pin.base, pin.head) == (base, head)
    assert pin.diff_sha256 == _sha(_git(checkout, "diff", "--full-index", base, head))
    assert pin.evidence == (EvidencePin("proof", BEFORE, _sha("pytest")), EvidencePin("check", START, _sha("green")))


def test_one_independent_case_per_initiative(tmp_path, recorded):
    def case_id(ticket):
        return _sha(f"{SPEC.experiment_id}\x1f{SPEC.sample_rule.salt}\x1f{PROJECT}#{ticket}")

    first, second = sorted([("7", case_id("7")), ("8", case_id("8"))], key=lambda item: item[1])
    cohort = _select(tmp_path, recorded)
    assert {(pin.work, pin.case_id) for pin in cohort.pins} == {
        (f"{PROJECT}#{first[0]}", first[1]), (f"{PROJECT}#9", case_id("9")),
    }
    assert [(row.case_id, row.reason) for row in cohort.sample.excluded] == [(second[1], "sibling-allocation")]

    opted_out = [dict(row, opted_in=row["work"] != f"{PROJECT}#{first[0]}") for row in recorded]
    cohort = _select(tmp_path, opted_out)
    assert {pin.work for pin in cohort.pins} == {f"{PROJECT}#{second[0]}", f"{PROJECT}#9"}
    assert cohort.by_reason() == {"not_opted_in": 1}


def test_calibration_controls_block_their_work_and_unit(tmp_path, recorded):
    controls = [AssignmentSubject(PROJECT, "9"), AssignmentSubject(PROJECT, "42", initiative_id="billing")]
    cohort = _select(tmp_path, recorded, calibration=controls)
    assert not cohort.sample.cases
    assert cohort.candidates == 3
    assert cohort.by_category()["calibration-overlap"] == 3


def test_calibration_control_blocks_the_unit_its_history_names(tmp_path, recorded):
    cohort = _select(tmp_path, recorded, calibration=[AssignmentSubject(PROJECT, "7")])
    assert {pin.work for pin in cohort.pins} == {f"{PROJECT}#9"}
    assert cohort.by_reason() == {"calibration": 2}


def test_finer_allocation_unit_still_keeps_one_case_per_initiative(tmp_path, recorded):
    spec = parse_experiment_spec(_valid_mapping(mode="replay", allocation_unit="parent"))
    cohort = _select(tmp_path, recorded, spec=spec)
    works = {pin.work for pin in cohort.pins}
    assert len(works) == 2 and f"{PROJECT}#9" in works
    assert cohort.by_reason() == {"sibling-allocation": 1}

    cohort = _select(tmp_path, recorded, spec=spec, calibration=[AssignmentSubject(PROJECT, "7")])
    assert {pin.work for pin in cohort.pins} == {f"{PROJECT}#9"}


@pytest.mark.parametrize("text", ["stale base proof", "see https://example.org/old"])
def test_evidence_for_another_base_is_neither_pinned_nor_screened(tmp_path, recorded, text):
    stale = _git(tmp_path / "checkout", "rev-parse", "HEAD~2").strip()
    recorded[2]["events"].append(dict(recorded[2]["events"][3], base=stale, text=text))
    cohort = _select(tmp_path, recorded)
    pin = next(pin for pin in cohort.pins if pin.work == f"{PROJECT}#9")
    assert pin.evidence == (EvidencePin("proof", BEFORE, _sha("pytest")), EvidencePin("check", START, _sha("green")))


@pytest.mark.parametrize("stale", ["base", "head"])
def test_actor_named_only_on_unreviewed_evidence_still_blinds_inputs(tmp_path, recorded, stale):
    events = recorded[2]["events"]
    events[3]["text"] = "Tests run by Alice"
    if stale == "base":
        base = _git(tmp_path / "checkout", "rev-parse", "HEAD~2").strip()
        events.append(dict(events[3], base=base, text="prior result", actor="Alice"))
    else:
        events[1]["actor"] = "Alice"
    cohort = _select(tmp_path, recorded)
    assert f"{PROJECT}#9" not in {pin.work for pin in cohort.pins}
    assert cohort.by_reason()["contaminated-input"] == 1
