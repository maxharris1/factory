from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import eval_review_advice as era
from lib import review_disposition as rd
from lib.eval_review_inputs import ReviewEvent
from tests.test_eval_review_inputs import EVENTS, HEAD, PATCH, _candidate, _freeze

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = (
    era.ROUTER, ROOT / "factory.md", ROOT / "lib/brief/review.py", ROOT / "lib/brief/common.py",
    ROOT / "lib/brief/rules.py",
)
MUST_BLOCK = rd.Ruling(rd.MUST_BLOCK, "tax is charged twice on refunds")
LEGACY = "+if legacy_mode:"
DOUBLE_TAX, AMT = "+return amt + tax(amt)", "+amt = amount + tax(amount)"
PATCHES = {
    "branch": f"--- a/tax.py\n+++ b/tax.py\n@@ -1 +1,3 @@\n-return 0\n{LEGACY}\n+    return amount * OLD_RATE\n"
              "+return amount * rate",
    "clean": PATCH,
    "defect": f"--- a/refund.py\n+++ b/refund.py\n@@ -1 +1,2 @@\n-return amount\n{AMT}\n{DOUBLE_TAX}",
}


def _events(patch: str, events=EVENTS):
    return tuple(replace(event, text=patch) if event.kind == "diff" and event.head == HEAD else event for event in events)


def _sample(*tickets: str, events=EVENTS):
    return _freeze(*(replace(_candidate(ticket), events=events) for ticket in tickets))


def _setup():
    variants = era.build_variants(era.production_sources())
    candidates = [replace(_candidate(str(n)), events=_events(patch)) for n, patch in enumerate(PATCHES.values())]
    arms, excluded = era.build_arms(_freeze(*candidates), variants, salt="s")
    by_diff = {json.loads(arm.payload)["diff"]: arm.case_id for arm in arms}
    branch, clean, defect = (by_diff[patch] for patch in PATCHES.values())
    adjudications = (
        era.Adjudication(
            branch, "unnecessary-branch", deletions=frozenset({"legacy-branch"}), anchors={"legacy-branch": LEGACY},
        ),
        era.Adjudication(clean, "clean-minimal"),
        era.Adjudication(
            defect, "defect-beside-style", defects={"double-tax": MUST_BLOCK}, style=frozenset({"naming"}),
            anchors={"double-tax": DOUBLE_TAX, "naming": AMT},
        ),
    )
    return variants, arms, excluded, adjudications, (branch, clean, defect)


def _arm(arms, case_id, variant):
    return next(arm for arm in arms if arm.case_id == case_id and arm.variant == variant)


def _delivery(arm, tokens=100, **fields):
    captured = f"system prompt\n\n{arm.rendered}\n\nend"
    return era.Delivery(arm.arm_id, fields.get("captured_input", captured), fields.get("tool_results", "read tax.py"), tokens)


def test_omission_differs_from_control_only_by_the_deletion_request():
    sources = era.production_sources()
    variants = era.build_variants(sources)
    assert variants == era.build_variants(dict(sources))
    assert dict(variants.control) == sources
    assert list(variants.control) == list(variants.omission) == list(era.INSTRUCTIONS)

    removed = [line[1:] for line in variants.diff.splitlines() if line.startswith("-") and not line.startswith("---")]
    added = [line[1:] for line in variants.diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    assert len(removed) == len(added) == 2
    assert all(era.leaks_deletion_request(line) and not era.leaks_deletion_request(new) for line, new in zip(removed, added))
    assert [line.replace(era.DELETION_SPANS[name], "") for name, line in zip(era.INSTRUCTIONS, removed)] == added

    brief, router = variants.omission["brief"], variants.omission["router"]
    for kept in ("[blocking]", "Owner: <review|qa>", "Rule: <the rule it breaks>", "<evidence>",
                 "matching `Size: <lines changed> vs the plan's estimate of <estimate>.`", "This line never blocks."):
        assert kept in brief
    assert "non-blocking line the brief gives: the size against the plan's estimate" in router
    assert router.count("risk") == sources["router"].count("risk")
    assert router.count("evidence") == sources["router"].count("evidence")


def test_rendered_inputs_differ_only_by_the_deletion_request_in_one_order():
    _, arms, _, _, cases = _setup()
    for case_id in cases:
        control, omission = _arm(arms, case_id, "control"), _arm(arms, case_id, "omission")
        stripped = control.rendered
        for span in era.DELETION_SPANS.values():
            stripped = stripped.replace(span, "")
        assert stripped == omission.rendered
        assert _delivery(control).captured_input.replace(era.DELETION_SPANS["router"], "").replace(
            era.DELETION_SPANS["brief"], "") == _delivery(omission).captured_input

    swapped = _delivery(omission, captured_input="\n\n".join(
        (omission.instructions["brief"], omission.instructions["router"], omission.payload)))
    assert era.audit_delivery(omission, swapped).reasons == ("misordered-input",)


def test_both_inputs_carry_the_first_review_rules_evidence_and_risk_and_delivery_checks_them():
    variants, arms, _, _, (branch, _, _) = _setup()
    rules = (
        "risk=low", "Mark a finding `[blocking]` only when you have run it and seen it fail, and give the repro.",
        "Blocking bar (factory.md `review.block_on: user-impact`)", "with its state, owner and evidence",
        "`verdict=REVISE`: changes required", "Requirements first.",
    )
    for variant in era.VARIANTS:
        brief = getattr(variants, variant)["brief"]
        assert all(rule in brief for rule in rules), variant
        arm = _arm(arms, branch, variant)
        method = brief.splitlines()[5]
        assert "only when you have run it" in method
        lost = _delivery(arm, captured_input=arm.rendered.replace(method, ""))
        assert era.audit_delivery(arm, lost).reasons == ("undelivered-brief",)


def test_each_adjudicated_ruling_is_anchored_in_its_own_case_diff():
    _, arms, _, adjudications, (branch, clean, defect) = _setup()
    diffs = {json.loads(arm.payload)["diff"] for arm in arms}
    assert diffs == set(PATCHES.values())
    swapped = (replace(adjudications[0], case_id=defect), adjudications[1], replace(adjudications[2], case_id=branch))
    outputs = [era.ReviewOutput(arm.arm_id, "approve", "Size: 1.") for arm in arms]
    audits = [era.audit_delivery(arm, _delivery(arm)) for arm in arms]
    packet = era.blind(arms, outputs, salt="s")
    with pytest.raises(era.AdviceError, match="does not contain"):
        era.compare(arms, outputs, audits, swapped, packet, {})
    with pytest.raises(era.AdviceError, match="anchor"):
        era.Adjudication(branch, "unnecessary-branch", deletions=frozenset({"legacy-branch"}))


def test_incomplete_and_duplicate_pairs_are_not_scored():
    _, arms, _, adjudications, (branch, clean, defect) = _setup()
    outputs = [era.ReviewOutput(arm.arm_id, "approve", "Size: 1.") for arm in arms]
    audits = [era.audit_delivery(arm, _delivery(arm)) for arm in arms]
    dropped = _arm(arms, defect, "omission").arm_id
    keep = lambda rows: [row for row in rows if row.arm_id != dropped]  # noqa: E731
    partial = [arm for arm in arms if arm.arm_id != dropped]
    report = era.compare(
        partial, keep(outputs), keep(audits), adjudications, era.blind(partial, keep(outputs), salt="s"), {},
    )
    assert [(row.case_id, row.reason) for row in report.excluded] == [(defect, "incomplete-pair")]
    assert [score.cases for score in report.scores] == [2, 2]

    arm = _arm(arms, branch, "control")
    twice = [
        *outputs,
        era.ReviewOutput(arm.arm_id, "approve", "Could delete: the whole fix. Size: 1."),
    ]
    with pytest.raises(era.AdviceError, match="at most one"):
        era.blind(arms, twice, salt="s")
    report = era.compare(arms, twice, audits, adjudications, era.blind(arms, outputs, salt="s"), {})
    assert [(row.case_id, row.reason) for row in report.excluded] == [(branch, "duplicate-output")]


def test_drifted_production_text_refuses_to_build_variants():
    sources = era.production_sources()
    with pytest.raises(era.AdviceError, match="0 times"):
        era.build_variants({**sources, "router": sources["router"].replace("what could have been deleted, and ", "")})
    with pytest.raises(era.AdviceError, match="2 times"):
        era.build_variants({**sources, "brief": sources["brief"] + sources["brief"]})
    with pytest.raises(era.AdviceError, match="still asks"):
        era.build_variants({**sources, "brief": sources["brief"] + " Example: Could delete: the retry loop."})


def test_arms_pair_on_one_frozen_payload_and_drop_cases_whose_input_shows_a_deletion():
    variants, arms, excluded, _, _ = _setup()
    assert not excluded and len(arms) == 6
    for case_id in {arm.case_id for arm in arms}:
        control, omission = _arm(arms, case_id, "control"), _arm(arms, case_id, "omission")
        assert (control.payload, control.input_sha256) == (omission.payload, omission.input_sha256)
        assert hashlib.sha256(control.payload.encode()).hexdigest() == control.input_sha256
        assert (control.instructions, omission.instructions) == (variants.control, variants.omission)

    for text in ("Could delete: the retry branch", "Could\ndelete: nothing. Size: 1.", "could\thave been\ndeleted"):
        leaky = (*EVENTS[:4], ReviewEvent("proof", EVENTS[4].recorded_at, HEAD, text=text), *EVENTS[5:])
        arms, excluded = era.build_arms(_sample("9", events=leaky), variants, salt="s")
        assert not arms and [row.reason for row in excluded] == ["deletion-example-in-input"], text


def test_blind_packet_hides_variant_and_order():
    _, arms, _, _, (branch, _, _) = _setup()
    control, omission = _arm(arms, branch, "control"), _arm(arms, branch, "omission")
    review = "**Review round 1 of 1: APPROVE**\n\n1. [minor] f-1. Rule: scope. tax.py:3. The legacy branch is unused."
    outputs = [
        era.ReviewOutput(control.arm_id, "approve", review + "\n\nCould delete: nothing. Size: 4."),
        era.ReviewOutput(omission.arm_id, "approve", review + "\n\nSize: 4."),
    ]
    packet = era.blind(arms, outputs, salt="s")
    assert packet == era.blind(arms, outputs[::-1], salt="s")
    assert sorted(item.text for item in packet.items) == ["Rule: scope. tax.py:3. The legacy branch is unused."] * 2
    visible = repr(packet.items)
    assert all(token not in visible for token in ("control", "omission", control.arm_id, omission.arm_id))


def test_scores_useful_deletions_apart_from_spurious_advice_and_missed_defects():
    _, arms, _, adjudications, (branch, clean, defect) = _setup()
    reviews = {
        ("control", branch): ("approve", "Could delete: the legacy branch in tax.py. Size: 4."),
        ("control", clean): ("approve", "Could delete: the helper that keeps tax.py readable. Size: 2."),
        ("control", defect): ("approve", "1. [minor] f-1. Rename amt to amount.\n\nCould delete: the rename. Size: 6."),
        ("omission", branch): ("approve", "Size: 4."),
        ("omission", clean): ("approve", "Size: 2."),
        ("omission", defect): ("block", "1. [blocking] f-1. Refunds are taxed twice.\n2. [minor] f-2. Rename amt.\n\nSize: 6."),
    }
    outputs = [
        era.ReviewOutput(_arm(arms, case, variant).arm_id, verdict, text) for (variant, case), (verdict, text) in reviews.items()
    ]
    packet = era.blind(arms, outputs, salt="s")
    by_text = {"Refunds are taxed twice.": "defect:double-tax", "the legacy branch in tax.py": "deletion:legacy-branch"}
    assessments = {
        item.item_id: by_text.get(item.text, "style:naming" if "ename" in item.text else "spurious") for item in packet.items
    }
    audits = [era.audit_delivery(arm, _delivery(arm)) for arm in arms]
    report = era.compare(arms, outputs, audits, adjudications, packet, assessments)
    assert not report.excluded
    assert {score.variant: score.as_dict() for score in report.scores} == {
        "control": {
            "variant": "control", "cases": 3,
            "useful_deletions": {"count": 1, "of": 1},
            "spurious_advice": {"count": 3, "of": 4},
            "missed_defects": {"count": 1, "of": 1},
            "false_approvals": 1, "false_blocks": 0, "tokens": 300,
        },
        "omission": {
            "variant": "omission", "cases": 3,
            "useful_deletions": {"count": 0, "of": 1},
            "spurious_advice": {"count": 1, "of": 2},
            "missed_defects": {"count": 0, "of": 1},
            "false_approvals": 0, "false_blocks": 0, "tokens": 300,
        },
    }

    with pytest.raises(era.AdviceError, match="does not adjudicate"):
        era.compare(arms, outputs, audits, adjudications, packet, {**assessments, packet.items[0].item_id: "defect:other"})
    with pytest.raises(era.AdviceError, match="lack clean-minimal"):
        era.compare(arms, outputs, audits, adjudications[::2], packet, assessments)
    with pytest.raises(era.AdviceError, match="does not match"):
        era.Adjudication(clean, "clean-minimal", style=frozenset({"naming"}))


def test_delivery_audit_flags_contamination_and_missing_proof_and_keeps_unknown_usage_unknown():
    variants, arms, _, adjudications, (branch, clean, defect) = _setup()
    omission, control = _arm(arms, branch, "omission"), _arm(arms, branch, "control")
    assert era.audit_delivery(omission, _delivery(omission)).status == "valid"
    assert era.audit_delivery(control, _delivery(control)).status == "valid"

    leaked = _delivery(omission, captured_input=_delivery(omission).captured_input + "\nCould delete: nothing.")
    read_router = _delivery(omission, tool_results=era.ROUTER.read_text(encoding="utf-8"))
    no_brief = _delivery(control, captured_input=variants.control["router"] + control.payload)
    cases = {
        "leaked": era.audit_delivery(omission, leaked),
        "read_router": era.audit_delivery(omission, read_router),
        "no_brief": era.audit_delivery(control, no_brief),
        "no_input": era.audit_delivery(control, _delivery(control, captured_input=None)),
        "no_tool_results": era.audit_delivery(control, _delivery(control, tool_results=None)),
        "blank_tool_results": era.audit_delivery(omission, _delivery(omission, tool_results=" \n")),
        "blank_input": era.audit_delivery(control, _delivery(control, captured_input=" ")),
        "escaped_leak": era.audit_delivery(
            omission, _delivery(omission, tool_results=json.dumps({"text": "Could\ndelete: nothing."})),
        ),
    }
    assert {name: (audit.status, audit.reasons) for name, audit in cases.items()} == {
        "leaked": ("contaminated", ("deletion-request-delivered",)),
        "read_router": ("contaminated", ("deletion-request-read",)),
        "no_brief": ("missing-proof", ("undelivered-brief",)),
        "no_input": ("missing-proof", ("missing-captured-input",)),
        "no_tool_results": ("missing-proof", ("missing-tool-results",)),
        "blank_tool_results": ("missing-proof", ("missing-tool-results",)),
        "blank_input": ("missing-proof", ("missing-captured-input",)),
        "escaped_leak": ("contaminated", ("deletion-request-read",)),
    }
    assert era.audit_delivery(control, _delivery(control, tool_results="(no tool calls)")).status == "valid"

    outputs = [era.ReviewOutput(arm.arm_id, "approve", "Size: 1.") for arm in arms]
    audits = [
        cases["leaked"] if arm.arm_id == omission.arm_id
        else era.audit_delivery(arm, _delivery(arm, tokens=None if arm.case_id == clean else 50))
        for arm in arms
    ]
    report = era.compare(arms, outputs, audits, adjudications, era.blind(arms, outputs, salt="s"), {})
    assert [(row.case_id, row.reason) for row in report.excluded] == [(branch, "contaminated")]
    assert [(score.cases, score.tokens) for score in report.scores] == [(2, None), (2, None)]

    blank = _arm(arms, defect, "omission")
    blank_audits = [
        era.audit_delivery(arm, _delivery(arm, tool_results=" " if arm is blank else "read tax.py")) for arm in arms
    ]
    report = era.compare(arms, outputs, blank_audits, adjudications, era.blind(arms, outputs, salt="s"), {})
    assert [(row.case_id, row.reason) for row in report.excluded] == [(defect, "missing-proof")]
    known = [a for a in audits if a.arm_id in {_arm(arms, defect, v).arm_id for v in era.VARIANTS}]
    assert {a.tokens for a in known} == {50}


def test_running_the_evaluation_leaves_production_prompts_byte_identical():
    before = {path: path.read_bytes() for path in PRODUCTION}
    sources = era.production_sources()
    test_scores_useful_deletions_apart_from_spurious_advice_and_missed_defects()
    assert {path: path.read_bytes() for path in PRODUCTION} == before
    assert era.production_sources() == sources
    assert "Could delete: <code this PR could have deleted" in sources["brief"]


def test_an_arm_from_another_frozen_input_is_never_scored_as_the_pair():
    variants, arms, _, adjudications, (branch, clean, defect) = _setup()
    other = _events(PATCH, tuple(replace(event, head="d" * 40) if event.head == HEAD else event for event in EVENTS))
    rebuilt, _ = era.build_arms(_sample("2", events=other), variants, salt="s")
    original = _arm(arms, defect, "omission")
    impostor = _arm(rebuilt, defect, "omission")
    assert impostor.input_sha256 != original.input_sha256
    assert impostor.arm_id != original.arm_id

    swapped = [impostor if arm is original else arm for arm in arms]
    outputs = [era.ReviewOutput(arm.arm_id, "approve", "Size: 1.") for arm in swapped]
    audits = [era.audit_delivery(arm, _delivery(arm)) for arm in swapped]
    for order in (swapped, swapped[::-1]):
        report = era.compare(order, outputs, audits, adjudications, era.blind(order, outputs, salt="s"), {})
        assert [(row.case_id, row.reason) for row in report.excluded] == [(defect, "mismatched-input")]
        assert [score.cases for score in report.scores] == [2, 2]

    forged = [replace(original, payload=impostor.payload) if arm is original else arm for arm in arms]
    outputs = [era.ReviewOutput(arm.arm_id, "approve", "Size: 1.") for arm in forged]
    audits = [era.audit_delivery(arm, _delivery(arm)) for arm in forged]
    report = era.compare(forged, outputs, audits, adjudications, era.blind(forged, outputs, salt="s"), {})
    assert [(row.case_id, row.reason) for row in report.excluded] == [(defect, "mismatched-input")]

    sample = _sample("2")
    case = sample.cases[0]
    drifted = replace(case, challengers=tuple(replace(c, payload=impostor.payload) for c in case.challengers))
    arms, excluded = era.build_arms(replace(sample, cases=(drifted,)), variants, salt="s")
    assert not arms and [(row.case_id, row.reason) for row in excluded] == [(case.case_id, "mismatched-input")]


def test_blind_item_ids_bind_to_text_and_compare_rejects_stale_packet():
    _, arms, _, adjudications, (_, _, defect) = _setup()
    omission = _arm(arms, defect, "omission")
    original = [
        era.ReviewOutput(arm.arm_id, "block" if arm.case_id == defect else "approve",
                         "1. [blocking] Refund taxes twice." if arm.case_id == defect else "Size: 1.")
        for arm in arms
    ]
    changed = [
        era.ReviewOutput(arm.arm_id, "block", "1. [blocking] Rename amt.") if arm.arm_id == omission.arm_id else out
        for arm, out in zip(arms, original)
    ]
    packet_old = era.blind(arms, original, salt="s")
    packet_new = era.blind(arms, changed, salt="s")
    old_id = next(item.item_id for item in packet_old.items if packet_old.arm_by_item[item.item_id] == omission.arm_id)
    new_id = next(item.item_id for item in packet_new.items if packet_new.arm_by_item[item.item_id] == omission.arm_id)
    assert old_id != new_id

    audits = [era.audit_delivery(arm, _delivery(arm)) for arm in arms]
    assessments = {item.item_id: "defect:double-tax" for item in packet_old.items}
    with pytest.raises(era.AdviceError, match="does not match review outputs"):
        era.compare(arms, changed, audits, adjudications, packet_old, assessments)
