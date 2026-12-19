from __future__ import annotations

import dataclasses
import hashlib

import pytest

from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, to_record
from lib.intent_snapshot import freeze
from lib.ready_evidence_check import Exclusion, ReadyEvidence, RequiredReceipt, check, report

HEAD = "ab" * 20
NOW = 1_000
CORRECTNESS = "Complete builder evidence does not establish product correctness; review and QA still decide."
INTENT = freeze(
    CriteriaEvidence(
        issue_key="6961",
        issue_url=None,
        source="issue",
        source_url=None,
        text="",
        criteria=(
            Criterion("ac-1", "Show the saved state before and after at two widths"),
            Criterion("ac-2", "Save is stored in the backend"),
            Criterion("ac-3", "The live saved banner appears"),
        ),
        cut=None,
        qa_criteria=("ac-3",),
    )
)
VISUAL, BACKEND, LIVE = INTENT.requirements
SLOTS = ("shot-before-390", "shot-before-1280", "shot-after-390", "shot-after-1280")
FOUR = tuple(RequiredReceipt(slot, VISUAL.id, "screenshot", "proof", "visual") for slot in SLOTS)


def entry(receipt_id: str, **overrides: object) -> dict[str, object]:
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
    return {"receipt_id": receipt_id, "receipt": to_record(dataclasses.replace(receipt, **overrides))}


def bound(*ids: str) -> list[dict[str, object]]:
    return [entry(i) for i in ids]


def run(declared=FOUR, manifest=(), **kwargs) -> ReadyEvidence:
    return check(declared, manifest, snapshot=INTENT, head=HEAD, now=NOW, **kwargs)


def test_three_valid_entries_name_exactly_the_missing_id():
    result = run(manifest=bound(*SLOTS[:3]))

    assert result.required == tuple(sorted(SLOTS))
    assert result.missing == ("shot-after-1280",)
    assert result.present == tuple(sorted(SLOTS[:3]))
    assert result.complete is False


def test_all_four_bound_to_current_revision_is_complete():
    result = run(manifest=bound(*SLOTS))

    assert result.missing == ()
    assert result.present == tuple(sorted(SLOTS))
    assert result.complete is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"tested_head": "cd" * 20},
        {"intent_revision": "0" * 16},
        {"expires_at": NOW},
        {"issue_key": "6962"},
        {"requirement_id": BACKEND.id},
        {"kind": "test-result"},
    ],
    ids=["other-head", "other-intent-revision", "expired", "other-issue", "other-requirement", "other-kind"],
)
def test_entry_bound_to_another_revision_does_not_count(overrides):
    result = run(manifest=[*bound(*SLOTS[:3]), entry("shot-after-1280", **overrides)])

    assert result.missing == ("shot-after-1280",)
    assert result.complete is False


@pytest.mark.parametrize(
    "bad",
    [
        "not a mapping",
        {"receipt_id": "shot-after-1280"},
        {"receipt_id": "shot-after-1280", "receipt": {"version": 99}},
        {"receipt_id": ["shot-after-1280"], "receipt": entry("shot-after-1280")["receipt"]},
        {"receipt_id": "shot-after-1280", "receipt": "x"},
    ],
    ids=["non-mapping", "no-receipt", "unreadable", "non-string-id", "non-mapping-receipt"],
)
def test_unreadable_entry_does_not_count(bad):
    result = run(manifest=[*bound(*SLOTS[:3]), bad])

    assert result.missing == ("shot-after-1280",)


def test_entry_for_an_undeclared_id_is_ignored():
    result = run(manifest=[*bound(*SLOTS[:3]), entry("shot-extra")])

    assert result.missing == ("shot-after-1280",)
    assert "shot-extra" not in result.present


def test_qa_owned_illustrative_and_backend_only_are_not_required():
    others = (
        RequiredReceipt("live-banner", LIVE.id, "screenshot", "proof", "visual"),
        RequiredReceipt("sketch", VISUAL.id, "screenshot", "illustrative", "visual"),
        RequiredReceipt("store-test", BACKEND.id, "test-result", "proof", "backend"),
        RequiredReceipt("live-sketch", LIVE.id, "screenshot", "illustrative", "backend"),
    )
    result = run(declared=(*FOUR, *others), manifest=bound(*SLOTS))

    assert result.required == tuple(sorted(SLOTS))
    assert result.excluded == (
        Exclusion("live-banner", "qa-owned"),
        Exclusion("live-sketch", "qa-owned"),
        Exclusion("sketch", "illustrative"),
        Exclusion("store-test", "backend-only"),
    )
    assert result.missing == ()
    assert result.complete is True


def test_complete_set_does_not_claim_correctness():
    live = RequiredReceipt("live-banner", LIVE.id, "screenshot", "proof", "visual")
    result = run(declared=(*FOUR, live), manifest=bound(*SLOTS))

    assert result.complete is True
    names = {f.name for f in dataclasses.fields(ReadyEvidence)} | set(dir(result))
    assert not {n for n in names if any(w in n for w in ("verdict", "pass", "approv", "correct"))}
    assert report(result).splitlines()[-1] == CORRECTNESS


def test_report_names_declared_ids_and_never_manifest_text():
    secret = "token=private-value"
    sketch = RequiredReceipt("sketch", VISUAL.id, "screenshot", "illustrative", "visual")
    manifest = [*bound(*SLOTS[:3]), {"receipt_id": secret, "receipt": {"claim": secret}}]
    text = report(run(declared=(*FOUR, sketch), manifest=manifest))

    assert text.splitlines() == [
        "Required builder evidence: 3 of 4 present.",
        "Missing: shot-after-1280",
        "Excluded: sketch (illustrative)",
        CORRECTNESS,
    ]
    for leaked in (secret, "builder/job-1", hashlib.sha256(b"shot-before-390").hexdigest(), "Saved state is shown"):
        assert leaked not in text


def test_declared_requirement_outside_snapshot_raises():
    with pytest.raises(ValueError):
        run(declared=(*FOUR, RequiredReceipt("orphan", "req-000000000000", "screenshot", "proof", "visual")))


def test_duplicate_declared_id_raises():
    with pytest.raises(ValueError):
        run(declared=(*FOUR, FOUR[0]))
