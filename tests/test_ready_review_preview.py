from __future__ import annotations

import dataclasses
import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from lib import intent_snapshot
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, to_record
from scripts import ready_review_preview

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ready_review_preview.py"
REPO = "acme/app"
OLD = "a" * 40
HEAD = "b" * 40
NOW = 1_000
INTENT = intent_snapshot.freeze(
    CriteriaEvidence(
        issue_key="12",
        issue_url=None,
        source="issue",
        source_url=None,
        text="",
        criteria=(Criterion("ac-1", "Show the saved state at two widths"), Criterion("ac-2", "Live banner")),
        cut=None,
        qa_criteria=("ac-2",),
    )
)
VISUAL, LIVE = INTENT.requirements
SLOTS = ("shot-390", "shot-1280")
DECLARED = [
    *({"id": slot, "requirement_id": VISUAL.id, "kind": "screenshot", "use": "proof", "surface": "visual"}
      for slot in SLOTS),
    {"id": "live-banner", "requirement_id": LIVE.id, "kind": "screenshot", "use": "proof", "surface": "visual"},
]
INPUTS = {"base": "base-1", "proof": "proof-1", "scope": "scope-1", "obligation": "cross-family"}


def _event(id: str, kind: str, at: int, head: str = HEAD, **fields) -> dict:
    return {"id": id, "kind": kind, "repo": REPO, "ticket": "12", "head": head, "at": at, **fields}


def _approval(job: str, at: int, head: str = HEAD) -> list[dict]:
    return [
        _event(f"{job}-q", "review", at, head, job=job, phase="queued"),
        _event(f"{job}-s", "review", at + 60, head, job=job, phase="started"),
        _event(f"{job}-v", "review", at + 660, head, job=job, phase="verdict", verdict="APPROVE", inputs=INPUTS),
    ]


def _entry(receipt_id: str) -> dict:
    receipt = EvidenceReceipt(
        issue_key=INTENT.issue_key,
        intent_revision=INTENT.revision,
        requirement_id=VISUAL.id,
        tested_head=HEAD,
        claim="Saved state is shown",
        observation="Screenshot captured",
        environment="Chromium",
        kind="screenshot",
        object_key=f"builder/job-1/{receipt_id}.png",
        sha256=hashlib.sha256(receipt_id.encode()).hexdigest(),
        expires_at=None,
    )
    return {"receipt_id": receipt_id, "receipt": to_record(receipt)}


def fixture(events: list[dict], present=SLOTS, *, listed: bool = True) -> dict:
    manifest = [_entry(slot) for slot in present]
    stored = {e["receipt"]["object_key"]: e["receipt"]["sha256"] for e in manifest} if listed else None
    return {
        "version": 1,
        "repo": REPO,
        "ticket": "12",
        "head": HEAD,
        "now": NOW,
        "events": events,
        "intent": intent_snapshot.to_record(INTENT),
        "declared": DECLARED,
        "manifest": manifest,
        "stored": stored,
    }


PENDING = [
    _event("r1", "ready", 0),
    _event("d1", "dispatch", 60, ready="r1", outcome="ready-awaiting-registration"),
]
REGISTERED = [
    _event("r1", "ready", 0),
    _event("g1", "registration", 30, ready="r1"),
    _event("d1", "dispatch", 60, ready="r1", outcome="queued-review"),
]
REJECTED = [
    _event("r1", "ready", 0),
    _event("d1", "dispatch", 60, ready="r1", outcome="rejected-ready-at-base"),
]
NEW_HEAD = [
    _event("r0", "ready", 0, OLD),
    _event("g0", "registration", 30, OLD, ready="r0"),
    *_approval("j1", 100, OLD),
    _event("r9", "ready", 900, OLD),
    _event("g9", "registration", 930, OLD, ready="r9"),
    *_approval("j2", 1000, OLD),
]


def write(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "preview.json"
    path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")
    return path


def run_script(tmp_path: Path, data: object) -> subprocess.CompletedProcess:
    command = [sys.executable, str(SCRIPT), str(write(tmp_path, data))]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def run_main(tmp_path: Path, capsys, data: object) -> tuple[int, str, str]:
    code = ready_review_preview.main([str(write(tmp_path, data))])
    out, err = capsys.readouterr()
    return code, out, err


def test_pending_registration_and_absent_artifact_are_both_gaps_without_a_ready_post(tmp_path):
    done = run_script(tmp_path, fixture(PENDING, present=SLOTS[:1]))

    assert (done.returncode, done.stderr) == (0, "")
    result = json.loads(done.stdout)
    assert result["gaps"] == [
        {"gap": "registration-pending", "ready": "r1"},
        {"gap": "evidence-missing", "receipt": "shot-1280"},
    ]
    assert result["registration"]["dispatch_outcomes"] == ["ready-awaiting-registration"]
    assert result["evidence"]["excluded"] == [{"receipt_id": "live-banner", "reason": "qa-owned"}]
    assert result["guidance"]["action"] == "await-registration"
    assert result["guidance"]["post_ready"] is False


def test_registered_new_head_and_rejected_post_get_distinct_guidance():
    registered = ready_review_preview.preview(fixture(REGISTERED))["guidance"]
    reviewed = ready_review_preview.preview(fixture([*REGISTERED, *_approval("j1", 100)]))["guidance"]
    new_head = ready_review_preview.preview(fixture(NEW_HEAD))["guidance"]
    rejected = ready_review_preview.preview(fixture(REJECTED))["guidance"]

    assert [g["action"] for g in (registered, new_head, rejected)] == [
        "await-review", "post-ready", "resolve-rejection",
    ]
    assert [g["post_ready"] for g in (registered, reviewed, new_head, rejected)] == [False, False, True, False]
    assert "returned APPROVE" in reviewed["next"] and "candidate repeat review" in reviewed["next"]
    assert "rejected-ready-at-base" in rejected["next"] and "will not be reconsidered" in rejected["next"]


@pytest.mark.parametrize(
    "data",
    [
        fixture(NEW_HEAD, present=SLOTS[:1]),
        fixture(NEW_HEAD, listed=False),
        fixture([_event("r1", "ready", 0)]),
        fixture(REJECTED, listed=False),
    ],
    ids=["missing-evidence", "unknown-evidence", "pending-without-dispatch", "rejected-unknown-evidence"],
)
def test_incomplete_records_never_propose_a_ready_post_or_bypass(data):
    guidance = ready_review_preview.preview(data)["guidance"]

    assert guidance["post_ready"] is False
    assert not any(word in guidance["next"].lower() for word in ("bypass", "skip", "override", "force", "anyway"))


def test_preview_executes_nothing(monkeypatch, tmp_path, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("the preview must stay offline")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    path = write(tmp_path, fixture(NEW_HEAD))
    before = path.read_bytes()

    assert ready_review_preview.main([str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["guidance"]["action"] == "post-ready"
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["preview.json"]


def test_clean_case_measures_repeat_reviews_and_unknowns_per_eligible_head(tmp_path, capsys):
    code, out, err = run_main(tmp_path, capsys, fixture(NEW_HEAD))

    assert (code, err) == (0, "")
    result = json.loads(out)
    assert result["gaps"] == []
    assert result["metrics"] == {
        "eligible_heads": 2,
        "candidate_repeat_reviews": 1,
        "unknowns": 0,
        "candidate_repeat_reviews_per_head": 0.5,
        "unknowns_per_head": 0.0,
        "per_head": [
            {"head": OLD, "candidate_repeat_reviews": 1, "unknowns": 0},
            {"head": HEAD, "candidate_repeat_reviews": 0, "unknowns": 0},
        ],
    }


def test_unknown_evidence_and_telemetry_count_against_their_head():
    data = fixture([*PENDING, *_approval("j1", 100, OLD)[2:], _event("r0", "ready", 0, OLD)], listed=False)

    metrics = ready_review_preview.preview(data)["metrics"]

    assert metrics["per_head"] == [
        {"head": OLD, "candidate_repeat_reviews": 0, "unknowns": 2},
        {"head": HEAD, "candidate_repeat_reviews": 0, "unknowns": 2},
    ]
    assert metrics["unknowns_per_head"] == 2.0


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({**fixture(PENDING), "version": 2}, "unsupported preview version 2; this reader knows 1"),
        ({**fixture(PENDING), "extra": 1}, "unsupported fields: extra"),
        ({k: v for k, v in fixture(PENDING).items() if k != "intent"}, "missing fields: intent"),
        (fixture([_event("x1", "comment", 0)]), "unknown kind: 'comment'"),
        (fixture([{**_event("d1", "dispatch", 0, outcome="queued-review")}]), "a record is missing the field 'ready'"),
        ({**fixture(PENDING), "declared": [{**DECLARED[0], "kind": "video"}]}, "unsupported kind, use or surface"),
        ("[1, 2", "Expecting"),
        ('{"version": 1, "note": "token=ghp_' + "x" * 36 + '"}', "input is not redacted"),
    ],
    ids=["version", "extra-field", "missing-field", "event-kind", "event-field", "receipt-kind", "json", "unredacted"],
)
def test_unsupported_input_exits_2_with_one_diagnostic(tmp_path, capsys, data, message):
    code, out, err = run_main(tmp_path, capsys, data)

    assert (code, out) == (2, "")
    assert err.startswith("ready_review_preview: unsupported input: ")
    assert message in err
    assert len(err.splitlines()) == 1


def test_dispatch_or_registration_without_its_ready_never_proposes_a_post():
    for events, links in ((PENDING[1:], ["d1"]), (REGISTERED[1:], ["g1", "d1"])):
        result = ready_review_preview.preview(fixture(events))

        assert result["gaps"] == [{"gap": "ready-unresolved", "links": links}]
        assert (result["guidance"]["action"], result["guidance"]["post_ready"]) == ("confirm-ready", False)


def test_review_activity_on_the_head_blocks_a_recovery_post():
    late = [_event("r1", "ready", 0), _event("d1", "dispatch", 60, ready="r1", outcome="rejected-unregistered-ready"),
            _event("g1", "registration", 3600, ready="r1")]
    approved = ready_review_preview.preview(fixture([*late, *_approval("j1", 3700)]))["guidance"]
    queued = ready_review_preview.preview(fixture([*late, *_approval("j1", 3700)[:1]]))["guidance"]
    recovered = ready_review_preview.preview(fixture(late))["guidance"]

    assert [(g["action"], g["post_ready"]) for g in (approved, queued, recovered)] == [
        ("await-review", False), ("await-review", False), ("post-ready", True),
    ]
    assert "returned APPROVE" in approved["next"] and "j1" in queued["next"]


def test_registered_guidance_follows_the_recorded_dispatch_outcome():
    ci_fix = [*REGISTERED[:2], _event("d1", "dispatch", 60, ready="r1", outcome="queued-ci-fix")]

    fixing = ready_review_preview.preview(fixture(ci_fix))["guidance"]
    queued = ready_review_preview.preview(fixture(REGISTERED))["guidance"]

    assert (fixing["action"], fixing["post_ready"]) == ("await-dispatch", False)
    assert "queued-ci-fix" in fixing["next"] and "queued its review" not in fixing["next"]
    assert queued["action"] == "await-review" and "queued its review" in queued["next"]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({**fixture(PENDING), "ticket": None}, "ticket must be a non-empty string"),
        ({**fixture(PENDING), "repo": 7}, "repo must be a non-empty string"),
        ({**fixture(PENDING, present=[]), "head": HEAD[:8], "declared": []}, "head must be a full hex revision"),
        ({**fixture([], present=[]), "declared": [{**DECLARED[0], "id": 34}]}, "fields must be non-empty strings"),
        (fixture([*REGISTERED, {**_approval("j1", 100)[2], "inputs": None}]), "events[4].inputs must be an object"),
        (fixture([{**PENDING[0], "id": 5}]), "events[1].id must be a non-empty string"),
        (fixture([{**PENDING[0], "at": "0"}]), "events[1].at must be seconds"),
        ({**fixture(PENDING), "ticket": " "}, "ticket must be a non-empty string without surrounding spaces"),
        ({**fixture(PENDING), "ticket": "12 "}, "ticket must be a non-empty string without surrounding spaces"),
        ({**fixture(PENDING), "repo": " acme/app"}, "repo must be a non-empty string without surrounding spaces"),
        ({**fixture([]), "version": True}, "unsupported preview version True"),
        ({**fixture([]), "version": 1.0}, "unsupported preview version 1.0"),
        ({**fixture([]), "stored": {key: 34 for key in fixture([])["stored"]}}, "stored values must be sha256 digests"),
        ({**fixture([]), "stored": {"k": "sha"}}, "stored values must be sha256 digests"),
    ],
    ids=["ticket", "repo", "short-head", "receipt-id", "null-inputs", "event-id", "event-at",
         "blank-ticket", "padded-ticket", "padded-repo", "bool-version", "float-version", "int-digest", "short-digest"],
)
def test_invalid_selectors_and_nested_types_exit_2(tmp_path, capsys, data, message):
    code, out, err = run_main(tmp_path, capsys, data)

    assert (code, out) == (2, "")
    assert err.startswith("ready_review_preview: unsupported input: ") and message in err
    assert len(err.splitlines()) == 1


LATE = [
    _event("r2", "ready", 100),
    _event("d2", "dispatch", 160, ready="r2", outcome="rejected-unregistered-ready"),
    _event("g2", "registration", 3600, ready="r2"),
]


def test_an_earlier_pending_ready_on_the_head_blocks_a_recovery_post():
    pending = ready_review_preview.preview({**fixture(PENDING + LATE), "now": 5000})
    elsewhere = ready_review_preview.preview({**fixture([
        _event("r1", "ready", 0, OLD),
        _event("d1", "dispatch", 60, OLD, ready="r1", outcome="ready-awaiting-registration"),
        *LATE,
    ]), "now": 5000})

    assert pending["gaps"] == [{"gap": "registration-pending", "ready": "r1"}]
    assert (pending["guidance"]["action"], pending["guidance"]["post_ready"]) == ("await-registration", False)
    assert "r1" in pending["guidance"]["next"]
    assert (elsewhere["guidance"]["action"], elsewhere["guidance"]["post_ready"]) == ("post-ready", True)


def test_a_review_dispatched_for_an_earlier_ready_on_the_head_blocks_a_recovery_post():
    reviewed = ready_review_preview.preview({**fixture(REGISTERED + LATE), "now": 5000})["guidance"]
    elsewhere = ready_review_preview.preview({**fixture([
        _event("r1", "ready", 0, OLD),
        _event("g1", "registration", 30, OLD, ready="r1"),
        _event("d1", "dispatch", 60, OLD, ready="r1", outcome="queued-review"),
        *LATE,
    ]), "now": 5000})["guidance"]

    assert (reviewed["action"], reviewed["post_ready"]) == ("await-review", False)
    assert "r1" in reviewed["next"] and "queued its review" in reviewed["next"]
    assert (elsewhere["action"], elsewhere["post_ready"]) == ("post-ready", True)


def test_an_answered_review_points_to_the_existing_verdict():
    answered = [*REGISTERED[:2], _event("d1", "dispatch", 60, ready="r1", outcome="answered-review")]

    guidance = ready_review_preview.preview(fixture(answered))["guidance"]

    assert (guidance["action"], guidance["post_ready"]) == ("read-verdict", False)
    assert "answered-review" in guidance["next"] and "existing verdict" in guidance["next"]
    assert "queued its review" not in guidance["next"]


def _leaves(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, (*path, index))
    else:
        yield path


def _replace(value, path, new):
    if not path:
        return new
    copy = dict(value) if isinstance(value, dict) else list(value)
    copy[path[0]] = _replace(value[path[0]], path[1:], new)
    return copy


def test_any_mistyped_field_exits_0_or_2_never_crashes(tmp_path, capsys):
    base = fixture([*REGISTERED, *_approval("j1", 100)])
    for path in _leaves(base):
        for new in (34, None, [], {}):
            code, _, err = run_main(tmp_path, capsys, _replace(base, path, new))
            assert code in (0, 2), (path, new, err)
            assert len(err.splitlines()) == (0 if code == 0 else 1), (path, new, err)
