from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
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


def _cli(root, records, *options, check=True):
    (root / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records))
    (root / "spec.json").write_text(json.dumps(_valid_mapping(mode="replay")))
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/review_cohort.py"), "--project", PROJECT,
         "--db", "snapshot.db", "--history", "history.jsonl", "--checkout", "checkout", "--spec", "spec.json",
         "--challenger", "claude=claude-opus", "--challenger", "codex=gpt-5", *options],
        capture_output=True, text=True, check=check, cwd=root,
    )


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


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
    (tmp_path / "calibration.json").write_text(json.dumps([
        {"repo": PROJECT, "ticket_id": "99", "initiative_id": "calibration"},
        {"repo": PROJECT, "ticket_id": "15"},
    ]))
    result = _cli(tmp_path, rows, "--calibration", "calibration.json", "--private", "private")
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
    pins = _rows(tmp_path / "private/cases.jsonl")
    assert sorted(pin["allocation_key"] for pin in pins) == ["initiative:billing", "initiative:cart"]
    assert [case["case_id"] for case in report["cases"]] == [pin["case_id"] for pin in pins]
    assert all(case["challengers"] == {"claude": "eligible", "codex": "eligible"} for case in report["cases"])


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


def test_summary_carries_only_counts_ids_versions_and_digests(tmp_path, recorded):
    (tmp_path / "calibration.json").write_text("[]")
    options = ("--calibration", "calibration.json", "--since", BEFORE, "--until", AFTER)
    result = _cli(tmp_path, recorded, *options, "--private", "private", "--summary", "summary.json")
    assert not result.stdout and not result.stderr
    summary = (tmp_path / "summary.json").read_text()
    report = json.loads(summary)
    assert set(report) == {
        "format", "experiment_id", "spec_sha256", "snapshot_sha256", "history_sha256", "calibration_sha256",
        "window", "candidates", "eligible", "excluded", "by_category", "by_reason", "cases", "cohort_sha256",
    }
    assert report["format"] == "review-cohort/1"
    assert report["experiment_id"] == SPEC.experiment_id
    assert report["spec_sha256"] == SPEC.spec_digest()
    assert report["snapshot_sha256"] == hashlib.sha256((tmp_path / "snapshot.db").read_bytes()).hexdigest()
    assert report["calibration_sha256"] == _sha("[]")
    assert report["window"] == {"since": BEFORE, "until": AFTER}
    for key in ("history_sha256", "cohort_sha256"):
        assert len(bytes.fromhex(report[key])) == 32
    cases = _rows(tmp_path / "private/cases.jsonl")
    exclusions = _rows(tmp_path / "private/exclusions.jsonl")
    assert len(cases) == 2 and len(exclusions) == 1
    assert exclusions[0]["reason"] == "sibling-allocation"
    assert {row["work"] for row in cases + exclusions} == {row["work"] for row in recorded}
    for row in cases + exclusions:
        assert row["case_id"] == _sha(f"{SPEC.experiment_id}\x1f{SPEC.sample_rule.salt}\x1f{row['work']}")
    for case in cases:
        assert case["as_of"] == case["boundary"] == START
        assert _sha(case["payload"]) == case["input_sha256"]
        assert json.loads(case["payload"])["ticket"] == f"Price item {case['work'][-1]}"
        assert case["challengers"] == {
            name: {"status": "eligible", "input_sha256": case["input_sha256"]} for name in CHALLENGERS
        }
    assert report["cases"] == [
        {"case_id": row["case_id"], "input_sha256": row["input_sha256"],
         "challengers": {"claude": "eligible", "codex": "eligible"}} for row in cases
    ]
    for text in (PROJECT, "billing", "cart", START, "Price item", "Add tax", "+reviewed", "pytest", "green",
                 cases[0]["base"], cases[0]["head"], "claude-opus", "gpt-5"):
        assert text not in summary

    replay = deepcopy(recorded[::-1])
    for row in replay:
        row["events"] = row["events"][::-1] * 2
    assert _cli(tmp_path, replay + recorded, *options).stdout == summary
    recorded[2]["events"][3]["text"] = "different proof"
    changed = json.loads(_cli(tmp_path, recorded, *options).stdout)
    assert changed["history_sha256"] != report["history_sha256"]
    assert changed["cohort_sha256"] != report["cohort_sha256"]


def test_private_output_is_owner_only_and_snapshot_and_checkout_stay_unchanged(tmp_path, recorded):
    checkout = tmp_path / "checkout"
    snapshot = tmp_path / "snapshot.db"
    private = tmp_path / "private"
    private.mkdir()
    private.chmod(0o755)
    (checkout / "price").write_text("local edits")

    def inputs():
        return (
            snapshot.stat().st_mtime_ns, hashlib.sha256(snapshot.read_bytes()).digest(),
            _git(checkout, "--no-optional-locks", "status", "--porcelain", "--ignored"),
            _git(checkout, "rev-parse", "HEAD"), _git(checkout, "for-each-ref"),
            hashlib.sha256((checkout / ".git/index").read_bytes()).digest(),
        )

    before = inputs()
    _cli(tmp_path, recorded, "--private", private)
    assert inputs() == before
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    assert {file.name: stat.S_IMODE(file.stat().st_mode) for file in private.iterdir()} == {
        "cases.jsonl": 0o600, "exclusions.jsonl": 0o600,
    }


@pytest.mark.parametrize("option,path", [
    ("--pins", "public.jsonl"), ("--private", "."), ("--private", "used"), ("--private", "checkout/new"),
    ("--private", "alias/new"), ("--summary", "snapshot.db"), ("--summary", "alias/new"),
    ("--summary", "hardlink"), ("--summary", "checkout/price"), ("--summary", "snapshot.db-wal"),
    ("--private", "empty-link"),
])
def test_cli_refuses_unsafe_output_paths(tmp_path, recorded, option, path):
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty-link").symlink_to(tmp_path / "empty")
    (tmp_path / "alias").symlink_to(tmp_path / "checkout")
    (tmp_path / "hardlink").hardlink_to(tmp_path / "snapshot.db")
    (tmp_path / "used").mkdir()
    (tmp_path / "used/keep").write_text("original")
    snapshot = (tmp_path / "snapshot.db").read_bytes()
    result = _cli(tmp_path, recorded, option, path, check=False)
    assert result.returncode != 0 and not result.stdout
    assert (tmp_path / "snapshot.db").read_bytes() == snapshot
    assert (tmp_path / "used/keep").read_text() == "original"
    assert not (tmp_path / "snapshot.db-wal").exists()
    assert not any((tmp_path / "empty").iterdir())
    assert not (tmp_path / "public.jsonl").exists()
    assert not (tmp_path / "cases.jsonl").exists()
    assert not (tmp_path / "used/cases.jsonl").exists()
    assert not _git(tmp_path / "checkout", "status", "--porcelain", "--ignored")


def test_fully_excluded_cohort_is_reported_explicitly(tmp_path, recorded):
    rows = [dict(row, opted_in=False, events=None) for row in recorded]
    result = _cli(tmp_path, rows, "--private", "private")
    report = json.loads(result.stdout)
    assert (report["candidates"], report["eligible"], report["excluded"]) == (3, 0, 3)
    assert report["by_reason"] == {"not_opted_in": 3}
    assert report["by_category"]["opt-out"] == 3
    assert report["cases"] == []
    assert (tmp_path / "private/cases.jsonl").read_bytes() == b""
    exclusions = _rows(tmp_path / "private/exclusions.jsonl")
    assert {row["work"] for row in exclusions} == {row["work"] for row in rows}
    assert all(row["reason"] == "not_opted_in" for row in exclusions)
    assert PROJECT not in result.stdout
    assert stat.S_IMODE((tmp_path / "private").stat().st_mode) == 0o700
    assert report["cohort_sha256"] == _sha(json.dumps({
        "cases": [], "exclusions": [{"case_id": row["case_id"], "reason": row["reason"]} for row in exclusions],
    }, sort_keys=True, separators=(",", ":")))
