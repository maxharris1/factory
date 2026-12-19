from __future__ import annotations

import dataclasses
import hashlib
import socket

import pytest

from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, read_record, to_record
from lib.intent_snapshot import freeze
from lib.ready_evidence_check import Exclusion, ReadyEvidence, Rejection, RequiredReceipt, check, report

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


LISTED = object()


def bound(*ids: str) -> list[dict[str, object]]:
    return [entry(i) for i in ids]


def listing(manifest) -> dict[str, str]:
    stored = {}
    for item in manifest:
        try:
            receipt = read_record(item["receipt"])
        except (TypeError, KeyError, ValueError):
            continue
        stored[receipt.object_key] = receipt.sha256
    return stored


def run(declared=FOUR, manifest=(), *, stored=LISTED) -> ReadyEvidence:
    if stored is LISTED:
        stored = listing(manifest)
    return check(declared, manifest, snapshot=INTENT, head=HEAD, stored=stored, now=NOW)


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


LAST = "shot-after-1280"
LAST_KEY = f"builder/job-1/{LAST}.png"
LAST_RECORD = entry(LAST)["receipt"]


@pytest.mark.parametrize(
    ("bad", "receipt_id", "reason", "listed"),
    [
        (entry(LAST, tested_head="cd" * 20), LAST, "stale", {}),
        (entry(LAST, intent_revision="0" * 16), LAST, "stale", {}),
        (entry(LAST, expires_at=NOW), LAST, "stale", {}),
        (entry(LAST, issue_key="6962"), LAST, "foreign", {}),
        (entry(LAST, requirement_id=BACKEND.id), LAST, "foreign", {}),
        (entry(LAST, kind="test-result"), LAST, "foreign", {}),
        ({**entry(LAST), "receipt_id": "shot-extra"}, None, "foreign", {}),
        ("not a mapping", None, "unreadable", {}),
        ({"receipt_id": LAST}, LAST, "unreadable", {}),
        ({"receipt_id": LAST, "receipt": {**LAST_RECORD, "version": 99}}, LAST, "unreadable", {}),
        ({"receipt_id": LAST, "receipt": {**LAST_RECORD, "extra": 1}}, LAST, "unreadable", {}),
        ({"receipt_id": [LAST], "receipt": LAST_RECORD}, None, "unreadable", {}),
        ({"receipt_id": LAST, "receipt": "x"}, LAST, "unreadable", {}),
        (entry(LAST), LAST, "unreadable", {LAST_KEY: "0" * 64}),
    ],
    ids=[
        "other-head",
        "other-intent-revision",
        "expired",
        "other-issue",
        "other-requirement",
        "other-kind",
        "undeclared-id",
        "non-mapping",
        "no-receipt",
        "wrong-version",
        "unknown-field",
        "non-string-id",
        "non-mapping-receipt",
        "listed-digest-differs",
    ],
)
def test_rejects_reference_as_proof(bad, receipt_id, reason, listed):
    manifest = [*bound(*SLOTS[:3]), bad]
    result = run(manifest=manifest, stored={**listing(bound(*SLOTS)), **listed})

    assert result.missing == (LAST,)
    assert result.present == tuple(sorted(SLOTS[:3]))
    assert result.unknown == ()
    assert result.rejected == (Rejection(4, receipt_id, reason),)
    assert result.complete is False


def test_duplicates_reject_every_colliding_entry():
    twice = run(manifest=[*bound(*SLOTS), entry(LAST)])

    assert twice.missing == (LAST,)
    assert twice.rejected == (Rejection(4, LAST, "duplicate"), Rejection(5, LAST, "duplicate"))

    shared = {"object_key": "builder/job-1/shared.png", "sha256": "f" * 64}
    reused = run(manifest=[*bound(*SLOTS[:2]), entry("shot-after-390", **shared), entry(LAST, **shared)])

    assert reused.missing == ("shot-after-1280", "shot-after-390")
    assert reused.present == tuple(sorted(SLOTS[:2]))
    assert reused.rejected == (Rejection(3, "shot-after-390", "duplicate"), Rejection(4, LAST, "duplicate"))


def test_stale_copy_does_not_make_a_fresh_entry_duplicate():
    result = run(manifest=[entry(LAST, tested_head="cd" * 20), *bound(*SLOTS)])

    assert result.present == tuple(sorted(SLOTS))
    assert result.rejected == (Rejection(1, LAST, "stale"),)
    assert result.complete is True


def test_entry_for_an_excluded_id_is_ignored():
    sketch = RequiredReceipt("sketch", VISUAL.id, "screenshot", "illustrative", "visual")
    result = run(declared=(*FOUR, sketch), manifest=[*bound(*SLOTS), entry("sketch", kind="test-result")])

    assert result.rejected == ()
    assert result.complete is True


@pytest.mark.parametrize(
    ("stored", "unknown"),
    [(None, tuple(sorted(SLOTS))), (listing(bound(*SLOTS[:3])), (LAST,))],
    ids=["no-listing", "key-not-listed"],
)
def test_unavailable_evidence_is_unknown(stored, unknown):
    result = run(manifest=bound(*SLOTS), stored=stored)

    assert result.unknown == unknown
    assert result.present == tuple(sorted(set(SLOTS) - set(unknown)))
    assert result.missing == ()
    assert result.rejected == ()
    assert result.complete is False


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


def test_report_omits_media_paths_and_links():
    link, private = "https://example.test/a.png", "/Users/someone/private/a.png"
    sketch = RequiredReceipt("sketch", VISUAL.id, "screenshot", "illustrative", "visual")
    manifest = [
        *bound(*SLOTS[:3]),
        entry(LAST, tested_head="cd" * 20),
        {**entry("shot-extra-1"), "receipt_id": link},
        {**entry("shot-extra-2"), "receipt_id": private},
    ]
    text = report(run(declared=(*FOUR, sketch), manifest=manifest, stored=listing(bound(*SLOTS[:2]))))

    assert text.splitlines() == [
        "Required builder evidence: 2 of 4 present.",
        "Missing: shot-after-1280",
        "Unknown: shot-after-390",
        "Rejected: entry 4 shot-after-1280 (stale), entry 5 (foreign), entry 6 (foreign)",
        "Excluded: sketch (illustrative)",
        CORRECTNESS,
    ]
    digests = [hashlib.sha256(i.encode()).hexdigest() for i in (*SLOTS, "shot-extra-1", "shot-extra-2")]
    for leaked in (link, private, "builder/job-1", "Saved state is shown", "Chromium", "//", "/Users/", *digests):
        assert leaked not in text


def test_check_makes_no_network_call(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network call")

    monkeypatch.setattr(socket, "socket", refuse)
    result = run(manifest=bound(*SLOTS), stored=None)

    assert report(result).splitlines()[0] == "Required builder evidence: 0 of 4 present."


def test_declared_requirement_outside_snapshot_raises():
    with pytest.raises(ValueError):
        run(declared=(*FOUR, RequiredReceipt("orphan", "req-000000000000", "screenshot", "proof", "visual")))


def test_duplicate_declared_id_raises():
    with pytest.raises(ValueError):
        run(declared=(*FOUR, FOUR[0]))
