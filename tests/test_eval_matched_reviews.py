from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import random

import pytest

from lib.eval_matched_reviews import (
    NOT_A_DEFECT,
    PACKET_KEYS,
    ArmReview,
    Manifest,
    MatchedCase,
    MatchError,
    Work,
    compare,
    digest,
    lock,
    packets,
    pin,
    quality,
    score,
)
from lib.review_disposition import MAY_DEFER, MUST_BLOCK


def _work(case_id: str) -> Work:
    return Work(
        project="proj-zeta",
        parent=f"parent-{case_id}",
        intent=f"intent-{case_id}",
        base=f"base-{case_id}",
        head=f"head-{case_id}",
    )


def _fixture() -> tuple[list[MatchedCase], list[ArmReview]]:
    cases = [
        MatchedCase(case_id=case_id, work=_work(case_id), writer="Writer-Q", evidence=f"evidence-{case_id}")
        for case_id in ("case-a", "case-b")
    ]
    reviews = [
        ArmReview(
            case_id=case.case_id,
            arm=arm,
            reviewer=reviewer,
            work=case.work,
            verdict="APPROVE" if arm == "arm-1" else "REQUEST_CHANGES",
            findings=() if arm == "arm-1" else (f"finding-{case.case_id}",),
            rounds=1 if arm == "arm-1" else 2,
            merged=True,
            served_model=f"model-{arm}",
        )
        for case in cases
        for arm, reviewer in (("arm-1", "reviewer-x"), ("arm-2", "reviewer-y"))
    ]
    return cases, reviews


def _replace_review(reviews: list[ArmReview], index: int, **changes: object) -> list[ArmReview]:
    return [dataclasses.replace(r, **changes) if i == index else r for i, r in enumerate(reviews)]


def test_pin_rejects_writer_overlap_calibration_reuse_and_changed_input() -> None:
    cases, reviews = _fixture()

    manifest = pin(cases, reviews, calibration_ids={"calib-case", "calib-parent"})
    shuffled_cases, shuffled_reviews = cases[::-1], reviews[:]
    random.Random(7).shuffle(shuffled_reviews)
    again = pin(shuffled_cases, shuffled_reviews, calibration_ids={"calib-parent", "calib-case"})
    assert again == manifest
    assert len(manifest.digest) == 64
    assert b"finding-case-b" in manifest.payload and b"model-arm-2" in manifest.payload

    def rejects(
        match: str, cases_: list[MatchedCase], reviews_: list[ArmReview], calibration: frozenset[str] = frozenset()
    ) -> None:
        with pytest.raises(MatchError, match=match):
            pin(cases_, reviews_, calibration_ids=calibration)

    rejects("case-a: reviewer is the writer", cases, _replace_review(reviews, 0, reviewer="writer-q "))
    rejects("case-a: reviewer in two arms", cases, _replace_review(reviews, 1, reviewer="Reviewer-X"))

    rejects("case-b: reused calibration", cases, reviews, frozenset({"case-b"}))
    rejects("case-a: reused calibration", cases, reviews, frozenset({"parent-case-a"}))

    for field in ("project", "parent", "intent", "base", "head"):
        changed = dataclasses.replace(reviews[3].work, **{field: "changed"})
        rejects("case-b: changed input", cases, _replace_review(reviews, 3, work=changed))

    rejects("case-z: unknown case", cases, [*reviews, dataclasses.replace(reviews[0], case_id="case-z")])
    rejects("case-a: duplicate arm", cases, [*reviews, dataclasses.replace(reviews[0], reviewer="reviewer-w")])
    rejects("case-a: duplicate case", [*cases, cases[0]], reviews)
    rejects("case-b: fewer than two arms", cases, reviews[:3])
    rejects("case-b: fewer than two arms", cases, reviews[:2])


def test_lock_holds_judge_blind_and_rejects_mismatched_inputs() -> None:
    cases, reviews = _fixture()
    reviews = _replace_review(reviews, 0, findings=("nit-case-a",))
    manifest = pin(cases, reviews, calibration_ids=())
    ledger, sent = packets(manifest, salt="salt-0")
    assert packets(manifest, salt="salt-0") == (ledger, sent)

    hidden = {"arm-1", "arm-2", "reviewer-x", "reviewer-y", "model-arm-1", "model-arm-2", "writer-q"}
    hidden |= {"approve", "request_changes", "parent-case"}
    keys = ("arm", "reviewer", "served_model", "verdict", "rounds", "merged", "writer", "case_id", "parent")
    for packet in sent:
        assert set(packet) == PACKET_KEYS
        text = json.dumps(packet).casefold()
        assert not [token for token in hidden if token in text]
        assert not [key for key in keys if f'"{key}"' in text]
    assert sorted(f["text"] for p in sent for f in p["findings"]) == ["finding-case-a", "finding-case-b", "nit-case-a"]

    for leak in ("Reviewer-Y says fix this", "REQUEST_CHANGES: no test", "model-arm-2 flagged", "ask writer-q"):
        leaky = pin(cases, _replace_review(reviews, 1, findings=(leak,)), calibration_ids=())
        with pytest.raises(MatchError, match="case-a: packet reveals identity"):
            packets(leaky, salt="salt-0")
    revised = [dataclasses.replace(r, verdict="REVISE", rounds=2) for r in reviews]
    history_leaks = (
        ("evidence", "rounds=2 merged=true"),
        ("finding", "Round 1: APPROVE. The regression persists."),
        ("finding", "Approved earlier; still broken"),
        ("finding", "The prior verdict missed this"),
        ("finding", "Since this was merged the cache is stale"),
        ("evidence", "merge state: open"),
        ("evidence", "second round of review"),
        ("evidence", "result\nrounds=2\nmerged=true"),
        ("finding", "The regression persists.\nAPPROVE"),
        ("evidence", '{"rounds": 2}'),
        ("evidence", '{"merged_at": "2026-12-12T00:00:00Z"}'),
        ("evidence", '{"mergedAt": "2026-12-12T00:00:00Z"}'),
        ("evidence", "{'round': 2}"),
        ("finding", "status:\tblocked"),
        ("evidence", '{"reReviewed": true}'),
        ("evidence", '{"re_reviewed": true}'),
        ("evidence", '{"review_round_count": 2}'),
        ("evidence", '{"roundCount": 2}'),
        ("evidence", '{"reviewRounds": 3}'),
        ("evidence", "After 2 rounds of review the regression persists."),
        ("finding", "After 2 rounds of review the regression persists."),
        ("finding", "Still broken after two rounds."),
        ("finding", "Raised again in the 2nd round"),
    )
    for where, leak in history_leaks:
        leaky_cases = [dataclasses.replace(cases[0], evidence=leak), cases[1]] if where == "evidence" else cases
        leaky_reviews = _replace_review(revised, 0, findings=(leak,)) if where == "finding" else revised
        with pytest.raises(MatchError, match="case-a: packet reveals review history or merge state"):
            packets(pin(leaky_cases, leaky_reviews, calibration_ids=()), salt="salt-0")
    for clean in (
        "Fix the merge conflict marker in setup.py",
        "Round the float before comparing",
        "Rounding error\nin the emerged_total helper",
        '{"approvals_required": 2}',
        "Round-trip the payload twice before comparing",
        '{"rounding_mode": "half_even", "reviewer_count": 2}',
    ):
        ok_reviews = _replace_review(revised, 0, findings=(clean,))
        _, ok_sent = packets(pin(cases, ok_reviews, calibration_ids=()), salt="salt-0")
        assert clean in [f["text"] for p in ok_sent for f in p["findings"]]
    with pytest.raises(MatchError, match="manifest changed"):
        packets(Manifest(manifest.payload.replace(b"head-case-a", b"head-case-z"), manifest.digest), salt="salt-0")

    by_case = {ledger["entries"][p["packet_id"]]["case_id"]: p for p in sent}
    first, second = (f["finding_id"] for f in by_case["case-a"]["findings"])
    ruled = {"rule": MUST_BLOCK, "reproduction": "pytest -k rename", "duplicate_of": None}
    judgment = {
        "packet_id": by_case["case-a"]["packet_id"],
        "packet_digest": digest(by_case["case-a"]),
        "judge": "judge-7",
        "findings": {first: ruled, second: {"rule": NOT_A_DEFECT, "reproduction": "", "duplicate_of": first}},
    }
    ledger_digest = digest(ledger)
    locked = lock(ledger, ledger_digest, [judgment])
    result = score(manifest, locked.payload, locked.digest)
    assert result["manifest_digest"] == manifest.digest and result["locked_digest"] == locked.digest
    assert result["unjudged"] == ["case-b"]
    rows = {(r["arm"], r["finding_index"]): r for r in result["rows"]}
    assert set(rows) == {("arm-1", 0), ("arm-2", 0)}
    assert {(r["case_id"], r["parent"]) for r in rows.values()} == {("case-a", "parent-case-a")}
    original, duplicate = sorted(rows.values(), key=lambda r: r["duplicate_of"] is not None)
    assert original["rule"] == MUST_BLOCK and original["reproduction"] == "pytest -k rename"
    assert duplicate["rule"] == NOT_A_DEFECT
    assert duplicate["duplicate_of"] == {"arm": original["arm"], "finding_index": original["finding_index"]}

    def refused(match: str, *judgments: dict, ledger_: dict = ledger) -> None:
        with pytest.raises(MatchError, match=match):
            lock(ledger_, ledger_digest, list(judgments))

    for judge in ("Reviewer-X", "served-model-arm-2", "writer-q.bot", "judge 7", ""):
        refused("independent judge required", judgment | {"judge": judge})
    refused("invalid judgment", judgment | {"verdict": "APPROVE"})
    refused("invalid judgment", {k: v for k, v in judgment.items() if k != "judge"})
    refused("invalid finding", judgment | {"findings": {first: ruled | {"model": "x"}, second: ruled}})
    refused("findings do not match", judgment | {"findings": {first: ruled}})
    refused("invalid finding", judgment | {"findings": {first: ruled | {"rule": "approve"}, second: ruled}})
    refused("invalid finding", judgment | {"findings": {first: ruled | {"duplicate_of": first}, second: ruled}})
    refused("invalid finding", judgment | {"findings": {first: ruled | {"reproduction": None}, second: ruled}})
    refused("unknown or duplicate packet", judgment, judgment)
    refused("unknown or duplicate packet", judgment | {"packet_id": "feed"})
    refused("packet digest mismatch", judgment | {"packet_digest": digest(by_case["case-b"])})
    refused("ledger changed", judgment, ledger_={**ledger, "salt": "salt-1"})

    with pytest.raises(MatchError, match="judgment lock changed"):
        score(manifest, locked.payload.replace(b"must-block", b"may-defer"), locked.digest)
    swapped = copy.deepcopy(ledger)
    entry = swapped["entries"][judgment["packet_id"]]["findings"]
    entry[first], entry[second] = entry[second], entry[first]
    relocked = lock(swapped, digest(swapped), [judgment])
    with pytest.raises(MatchError, match="ledger or inputs changed"):
        score(manifest, relocked.payload, relocked.digest)
    edited = pin(cases, _replace_review(reviews, 1, findings=("finding-case-a-edited",)), calibration_ids=())
    with pytest.raises(MatchError, match="ledger or inputs changed"):
        score(edited, locked.payload, locked.digest)

    with pytest.raises(MatchError, match="reviewer is the writer"):
        pin(cases, _replace_review(reviews, 2, reviewer="Writer-Q"), calibration_ids=())
    with pytest.raises(MatchError, match="reused calibration"):
        pin(cases, reviews, calibration_ids={"case-a"})
    with pytest.raises(MatchError, match="changed input"):
        moved = dataclasses.replace(reviews[2].work, head="head-other")
        pin(cases, _replace_review(reviews, 2, work=moved), calibration_ids=())


def test_quality_measures_count_each_outcome_once_per_parent() -> None:
    parents = {
        "case-a": "parent-1",
        "case-b": "parent-2",
        "case-c": "parent-3",
        "case-d": "parent-4",
        "case-e": "parent-4",
        "case-f": "parent-5",
    }
    arms = {
        "case-a": (("REQUEST_CHANGES", ("Null input crashes the parser",), 2), ("REVISE", ("Parser dies on null",), 2)),
        "case-b": (("APPROVE", (), 1), ("REQUEST_CHANGES", ("Off-by-one in the pager",), 2)),
        "case-c": (("REQUEST_CHANGES", ("Rename the helper",), 3), ("APPROVE", (), 1)),
        "case-d": (("APPROVE", ("Docstring typo",), 1), ("APPROVE", (), 1)),
        "case-e": (("REVISE", ("Prefer a tuple here",), 2), ("APPROVE", (), 1)),
        "case-f": (("APPROVE", (), 2), ("APPROVE", (), 1)),
    }
    cases = [
        MatchedCase(
            case_id=case_id,
            work=dataclasses.replace(_work(case_id), parent=parent),
            writer="Writer-Q",
            evidence=f"evidence-{case_id}",
        )
        for case_id, parent in parents.items()
    ]
    reviews = [
        ArmReview(
            case_id=case.case_id,
            arm=arm,
            reviewer=reviewer,
            work=case.work,
            verdict=verdict,
            findings=findings,
            rounds=rounds,
            merged=True,
        )
        for case in cases
        for (arm, reviewer), (verdict, findings, rounds) in zip(
            (("arm-1", "reviewer-x"), ("arm-2", "reviewer-y")), arms[case.case_id]
        )
    ]
    manifest = pin(cases, reviews, calibration_ids=())
    ledger, sent = packets(manifest, salt="salt-0")
    ids = {
        entry["case_id"]: {tuple(where): ref for ref, where in entry["findings"].items()}
        for entry in ledger["entries"].values()
    }

    def ruling(rule: str, reproduction: str = "", duplicate_of: str | None = None) -> dict:
        return {"rule": rule, "reproduction": reproduction, "duplicate_of": duplicate_of}

    rulings = {
        "case-a": {
            ("arm-1", 0): ruling(MUST_BLOCK, "pytest -k null_input"),
            ("arm-2", 0): ruling(NOT_A_DEFECT, duplicate_of=ids["case-a"][("arm-1", 0)]),
        },
        "case-b": {("arm-2", 0): ruling(MUST_BLOCK, "pytest -k pager")},
        "case-c": {("arm-1", 0): ruling(MUST_BLOCK, "  ")},
        "case-d": {("arm-1", 0): ruling(MAY_DEFER)},
        "case-e": {("arm-1", 0): ruling(NOT_A_DEFECT)},
    }
    by_id = {p["packet_id"]: p for p in sent}
    judgments = []
    for packet_id, entry in ledger["entries"].items():
        case_id = entry["case_id"]
        if case_id in rulings:
            judgments.append(
                {
                    "packet_id": packet_id,
                    "packet_digest": digest(by_id[packet_id]),
                    "judge": "judge-7",
                    "findings": {ids[case_id][where]: r for where, r in rulings[case_id].items()},
                }
            )
    locked = lock(ledger, digest(ledger), judgments)

    measures = quality(manifest, locked.payload, locked.digest)

    assert measures == {
        "arm-1": {
            "catches": 1,
            "clean_approvals": 0,
            "false_blocks": 1,
            "unnecessary_rounds": 2,
            "material_misses": 1,
            "justified_deferrals": 1,
            "unjudged": 1,
            "parents": 5,
        },
        "arm-2": {
            "catches": 2,
            "clean_approvals": 2,
            "false_blocks": 0,
            "unnecessary_rounds": 0,
            "material_misses": 0,
            "justified_deferrals": 0,
            "unjudged": 1,
            "parents": 5,
        },
    }
    outcomes = ("catches", "clean_approvals", "false_blocks", "material_misses", "justified_deferrals", "unjudged")
    for counts in measures.values():
        assert sum(counts[name] for name in outcomes) == counts["parents"]

    first, second = ids["case-a"][("arm-1", 0)], ids["case-a"][("arm-2", 0)]
    chained = next(j for j in judgments if second in j["findings"])
    chained = chained | {
        "findings": {
            first: ruling(MUST_BLOCK, "pytest -k null_input", duplicate_of=second),
            second: ruling(NOT_A_DEFECT, duplicate_of=first),
        }
    }
    with pytest.raises(MatchError, match="invalid finding"):
        lock(ledger, digest(ledger), [chained])
    with pytest.raises(MatchError, match="case-a: unknown verdict in arm arm-1"):
        pin(cases, _replace_review(reviews, 0, verdict="LGTM"), calibration_ids=())
    with pytest.raises(MatchError, match="case-a: invalid rounds in arm arm-1"):
        pin(cases, _replace_review(reviews, 0, rounds=0), calibration_ids=())


def _judged(cases: list[MatchedCase], reviews: list[ArmReview], rulings: dict[tuple[str, str, int], dict]):
    manifest = pin(cases, reviews, calibration_ids=())
    ledger, sent = packets(manifest, salt="salt-0")
    blank = {"rule": NOT_A_DEFECT, "reproduction": "", "duplicate_of": None}
    judgments = [
        {
            "packet_id": packet["packet_id"],
            "packet_digest": digest(packet),
            "judge": "judge-7",
            "findings": {
                ref: rulings.get((ledger["entries"][packet["packet_id"]]["case_id"], *where), blank)
                for ref, where in ledger["entries"][packet["packet_id"]]["findings"].items()
            },
        }
        for packet in sent
    ]
    locked = lock(ledger, digest(ledger), judgments)
    return manifest, locked.payload, locked.digest


def _paired_fixture(catcher: str = "arm-2") -> tuple[list[MatchedCase], list[ArmReview], dict]:
    cases = [
        MatchedCase(case_id=f"case-{i}", work=_work(str(i)), writer="Writer-Q", evidence=f"evidence-{i}")
        for i in range(6)
    ]
    reviews = []
    rulings = {}
    for i, case in enumerate(cases):
        for arm, reviewer in (("arm-1", "reviewer-x"), ("arm-2", "reviewer-y")):
            catches = arm == catcher
            reviews.append(
                ArmReview(
                    case_id=case.case_id,
                    arm=arm,
                    reviewer=reviewer,
                    work=case.work,
                    verdict="REQUEST_CHANGES" if catches else "APPROVE",
                    findings=(f"Null input crashes parser {i}",) if catches else (),
                    rounds=2 if catches else 1 + i % 2,
                    merged=True,
                    served_model=f"model-{arm}",
                    queue_seconds=10.0 if catches else 30.0,
                    active_seconds=100.0 if catches else 40.0,
                    cost_usd=0.5 if catches else 0.25,
                )
            )
        rulings[(case.case_id, catcher, 0)] = {
            "rule": MUST_BLOCK,
            "reproduction": f"pytest -k null_{i}",
            "duplicate_of": None,
        }
    return cases, reviews, rulings


def test_limits_swap_arms_and_withhold_winner() -> None:
    cases, reviews, rulings = _paired_fixture()
    judged = _judged(cases, reviews, rulings)
    forward = compare(*judged, baseline="arm-1", treatment="arm-2", min_units=6)
    reverse = compare(*judged, baseline="arm-2", treatment="arm-1", min_units=6)

    assert forward["winner"] == reverse["winner"] == "arm-2"
    assert forward["reasons"] == reverse["reasons"] == []
    assert forward["independent_units"] == reverse["independent_units"] == 6
    assert set(forward["paired"]) == {"catches", "material_misses", "false_blocks", "unnecessary_rounds"}
    for measure, there in forward["paired"].items():
        back = reverse["paired"][measure]
        assert back["pairs"] == there["pairs"] == 6
        assert back["estimator"] == there["estimator"]
        assert back["effect"] == pytest.approx(-there["effect"])
        low, high = there["ci"]
        assert back["ci"] == pytest.approx([-high, -low], abs=1e-12)
    assert forward["paired"]["catches"]["effect"] == 1.0 and forward["paired"]["catches"]["ci"][0] > 0
    assert forward["paired"]["material_misses"]["ci"][1] < 0
    assert forward["paired"]["unnecessary_rounds"]["effect"] == pytest.approx(-0.5)
    for block in ("coverage", "queue_seconds", "active_seconds", "cost_usd"):
        assert forward[block] == reverse[block]

    assert forward["coverage"] == {"parents": 6, "matched": 6, "unmatched": [], "unjudged": []}
    assert forward["queue_seconds"] == {"arm-1": {"total": 180.0, "missing": 0}, "arm-2": {"total": 60.0, "missing": 0}}
    assert forward["active_seconds"] == {
        "arm-1": {"total": 240.0, "missing": 0},
        "arm-2": {"total": 600.0, "missing": 0},
    }
    assert forward["cost_usd"] == {"arm-1": {"total": 1.5, "missing": 0}, "arm-2": {"total": 3.0, "missing": 0}}
    spend_keys = {"queue_seconds", "active_seconds", "cost_usd", "cost", "spend"}
    assert not spend_keys & {key for estimate in forward["paired"].values() for key in estimate}
    assert not spend_keys & {key for counts in quality(*judged).values() for key in counts}

    relabeled = _judged(*_paired_fixture(catcher="arm-1"))
    swapped = compare(*relabeled, baseline="arm-1", treatment="arm-2", min_units=6)
    assert swapped["paired"] == reverse["paired"]
    assert swapped["winner"] == "arm-1" and swapped["independent_units"] == 6
    for block in ("queue_seconds", "active_seconds", "cost_usd"):
        assert swapped[block] == {"arm-1": reverse[block]["arm-2"], "arm-2": reverse[block]["arm-1"]}

    def withheld(reason: str, reviews_: list[ArmReview], min_units: int = 6) -> None:
        judged_ = _judged(cases, reviews_, rulings)
        for baseline, treatment in (("arm-1", "arm-2"), ("arm-2", "arm-1")):
            report = compare(*judged_, baseline=baseline, treatment=treatment, min_units=min_units)
            assert report["winner"] is None
            assert reason in report["reasons"]

    for served in (None, "", "  ", "unknown", " Unknown "):
        withheld("unknown served model: arm-1", _replace_review(reviews, 4, served_model=served))
    withheld("unknown spend: arm-2", _replace_review(reviews, 5, cost_usd=None))
    withheld("sparse: 6 independent units < min_units 7", reviews, min_units=7)
    rearmed = [dataclasses.replace(r, arm="arm-3") if (r.case_id, r.arm) == ("case-3", "arm-2") else r for r in reviews]
    withheld("unmatched arm: proj-zeta/parent-3", rearmed, min_units=1)
    report = compare(*_judged(cases, rearmed, rulings), baseline="arm-1", treatment="arm-2", min_units=1)
    assert report["coverage"] == {"parents": 6, "matched": 5, "unmatched": ["proj-zeta/parent-3"], "unjudged": []}

    moved = dataclasses.replace(cases[0].work, project="proj-eta")
    elsewhere = dataclasses.replace(cases[0], case_id="case-9", work=moved)
    copied = [
        dataclasses.replace(r, case_id="case-9", work=elsewhere.work, arm="arm-3" if r.arm == "arm-2" else r.arm)
        for r in reviews
        if r.case_id == "case-0"
    ]
    for baseline, treatment in (("arm-1", "arm-2"), ("arm-2", "arm-1")):
        judged_ = _judged([*cases, elsewhere], reviews + copied, rulings)
        report = compare(*judged_, baseline=baseline, treatment=treatment, min_units=1)
        assert report["winner"] is None
        assert "unmatched arm: proj-eta/parent-0" in report["reasons"]
        assert report["coverage"]["parents"] == 7 and report["independent_units"] == 6
    assert quality(*judged_)["arm-1"]["parents"] == 7

    unpriced_reviews = _replace_review(reviews, 5, cost_usd=None)
    unpriced = compare(*_judged(cases, unpriced_reviews, rulings), baseline="arm-1", treatment="arm-2", min_units=6)
    assert unpriced["cost_usd"]["arm-2"] == {"total": None, "missing": 1}

    with pytest.raises(MatchError, match="case-0: invalid time or cost in arm arm-1"):
        pin(cases, _replace_review(reviews, 0, cost_usd=-1.0), calibration_ids=())
    with pytest.raises(MatchError, match="baseline and treatment must differ"):
        compare(*judged, baseline="arm-1", treatment="arm-1", min_units=6)
    with pytest.raises(MatchError, match="arm-9: no case holds this arm"):
        compare(*judged, baseline="arm-1", treatment="arm-9", min_units=6)


def test_compare_reads_manifest_pinned_without_spend_fields() -> None:
    cases, reviews, rulings = _paired_fixture()
    current, _, _ = _judged(cases, reviews, rulings)
    stored = json.loads(current.payload)
    for case in stored["cases"]:
        for arm in case["arms"]:
            for field in ("queue_seconds", "active_seconds", "cost_usd"):
                del arm[field]
    payload = json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
    legacy = Manifest(payload=payload, digest=hashlib.sha256(payload).hexdigest())
    ledger, sent = packets(legacy, salt="salt-0")
    blank = {"rule": NOT_A_DEFECT, "reproduction": "", "duplicate_of": None}
    judgments = [
        {
            "packet_id": packet["packet_id"],
            "packet_digest": digest(packet),
            "judge": "judge-7",
            "findings": {
                ref: rulings.get((ledger["entries"][packet["packet_id"]]["case_id"], *where), blank)
                for ref, where in ledger["entries"][packet["packet_id"]]["findings"].items()
            },
        }
        for packet in sent
    ]
    locked = lock(ledger, digest(ledger), judgments)

    assert quality(legacy, locked.payload, locked.digest)["arm-2"]["parents"] == 6
    for baseline, treatment in (("arm-1", "arm-2"), ("arm-2", "arm-1")):
        report = compare(legacy, locked.payload, locked.digest, baseline=baseline, treatment=treatment, min_units=6)
        assert report["winner"] is None
        assert report["reasons"] == ["unknown spend: arm-1", "unknown spend: arm-2"]
        for field in ("queue_seconds", "active_seconds", "cost_usd"):
            assert report[field] == {"arm-1": {"total": None, "missing": 6}, "arm-2": {"total": None, "missing": 6}}
