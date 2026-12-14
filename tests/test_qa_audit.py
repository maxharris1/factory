from __future__ import annotations

import ast
import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt
from lib.intent_snapshot import freeze
from lib.qa_attribution import Check, LaneProof, attribute_run_failure
from lib.qa_audit import AskedScenario, Gap, LaneEvidence, RunIdentity, audit
from lib.qa_storage import lane_prefix

START = "a" * 40
METHOD = "verify-shop"
S1 = AskedScenario(id="s-1", after="s-1/after.png", pass_output="s-1/pass.txt", video="s-1/video.webm")
S2 = AskedScenario(id="s-2", after="s-2/after.png", pass_output="s-2/pass.txt")


def _entry(scenario: AskedScenario, result: str = "verified") -> dict:
    paths = [p for p in (scenario.after, scenario.pass_output, scenario.video) if p]
    return {
        "id": scenario.id,
        "criterion": "ac-1",
        "result": result,
        "artifacts": [{"path": p, "sha256": "0" * 64, "size": 1} for p in paths],
        "observed": "the table shows three lines",
        "findings": [],
    }


def _lane(entries: list[dict], *, lane: int = 1, mismatches: list[dict] | None = None, drop: tuple[str, ...] = (), **result_fields) -> LaneEvidence:
    listed = [a for e in entries if isinstance(e, dict) for a in e["artifacts"] if isinstance(a, dict)]
    files = [a["path"] for a in listed if isinstance(a["path"], str) and a["path"] not in drop]
    result = {"run_id": "run-1", "lane": lane, "commit": START, "method": METHOD, "scenarios": entries, **result_fields}
    manifest = {
        "run_id": "run-1",
        "lane": lane,
        "commit": result.get("commit"),
        "files": [{"path": p, "sha256": "0" * 64, "size": 1} for p in files] + [{"path": "result.json", "sha256": "1" * 64, "size": 9}],
        "mismatches": mismatches or [],
    }
    return LaneEvidence(lane=lane, commit=START, method=METHOD, result=result, manifest=manifest)


def _run(lanes: list[LaneEvidence], asked: tuple[AskedScenario, ...] = (S1, S2), head: str = START):
    return audit(lanes, asked, start_commit=START, current_head=head)


def test_a_run_that_passes_all_five_checks_is_clean() -> None:
    lanes = [_lane([_entry(S1)]), _lane([_entry(S2, "needs-human")], lane=2)]

    assert _run(lanes) == "clean"


def test_a_verified_scenario_without_its_after_screenshot_yields_one_gap_naming_it() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], drop=(S1.after,))]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario) for g in gaps] == [("artifact-missing", "s-1")]


def test_a_listed_after_screenshot_that_never_arrived_still_yields_one_gap() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], drop=(S1.after,), mismatches=[{"path": S1.after, "reason": "missing"}])]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario) for g in gaps] == [("artifact-missing", "s-1")]


def test_a_verified_scenario_missing_its_video_or_pass_output_yields_a_gap_each() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], drop=(S1.video, S2.pass_output))]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario) for g in gaps] == [("artifact-missing", "s-1"), ("artifact-missing", "s-2")]


def test_a_scenario_that_asked_for_no_video_needs_none() -> None:
    assert _run([_lane([_entry(S1), _entry(S2)])]) == "clean"


def test_a_sha256_mismatch_on_an_artifact_a_verified_scenario_relies_on_yields_a_gap() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], mismatches=[{"path": S1.after, "reason": "sha256"}])]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("artifact-mismatch", "s-1", 1)]


def test_a_sha256_mismatch_on_an_artifact_of_a_failed_scenario_yields_no_gap() -> None:
    lanes = [_lane([_entry(S1, "failed"), _entry(S2)], mismatches=[{"path": S1.after, "reason": "sha256"}])]

    assert _run(lanes) == "clean"


def test_a_mismatch_on_an_extra_artifact_a_verified_scenario_listed_yields_a_gap() -> None:
    entry = _entry(S2)
    entry["artifacts"].append({"path": "s-2/trace.zip", "sha256": "0" * 64, "size": 1})
    lanes = [_lane([_entry(S1), entry], mismatches=[{"path": "s-2/trace.zip", "reason": "size"}])]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario) for g in gaps] == [("artifact-mismatch", "s-2")]


@pytest.mark.parametrize(
    ("listed", "recorded"),
    [
        ("./s-2//trace.zip", "s-2/trace.zip"),
        ("s-2/trace.zip", "./s-2/trace.zip"),
        ("./s-2/./after.png", "s-2//after.png"),
    ],
)
def test_a_mismatch_matches_a_verified_scenarios_artifact_however_either_side_spells_it(listed: str, recorded: str) -> None:
    entry = _entry(S2)
    entry["artifacts"].append({"path": listed, "sha256": "0" * 64, "size": 1})
    lanes = [_lane([_entry(S1), entry], mismatches=[{"path": recorded, "reason": "missing"}])]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario) for g in gaps] == [("artifact-mismatch", "s-2")]


def test_a_mismatch_on_a_file_no_verified_scenario_relies_on_yields_no_gap() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], mismatches=[{"path": "network.json", "reason": "invalid network.json"}])]

    assert _run(lanes) == "clean"


def test_a_listed_scenario_in_no_lane_result_yields_a_gap_naming_it() -> None:
    gaps = _run([_lane([_entry(S1)])])

    assert [(g.kind, g.scenario) for g in gaps] == [("scenario-missing", "s-2")]


def test_a_scenario_with_an_unknown_result_counts_as_missing_and_malformed() -> None:
    gaps = _run([_lane([_entry(S1), _entry(S2, "pass")])])

    assert [(g.kind, g.scenario) for g in gaps] == [("evidence-malformed", None), ("scenario-missing", "s-2")]


def test_each_of_the_four_results_counts_as_reported() -> None:
    for result in ("verified", "failed", "inconclusive", "needs-human"):
        assert _run([_lane([_entry(S1), _entry(S2, result)])]) == "clean"


def test_a_lane_result_with_no_commit_yields_a_gap() -> None:
    lane = _lane([_entry(S1), _entry(S2)])
    del lane.result["commit"]

    gaps = _run([lane])

    assert [(g.kind, g.lane, g.scenario) for g in gaps] == [("lane-commit", 1, None)]


def test_a_lane_result_naming_another_commit_or_method_yields_a_gap_each() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], commit="b" * 40, method="fallback-playwright")]

    gaps = _run(lanes)

    assert [(g.kind, g.lane) for g in gaps] == [("lane-commit", 1), ("lane-method", 1)]


def test_a_moved_head_yields_exactly_one_head_moved_gap() -> None:
    lanes = [_lane([_entry(S1)]), _lane([_entry(S2)], lane=2)]

    gaps = _run(lanes, head="c" * 40)

    assert gaps == (Gap(kind="head-moved", scenario=None, lane=None, detail=gaps[0].detail),)


def test_a_malformed_result_fails_closed_instead_of_raising() -> None:
    lane = LaneEvidence(lane=1, commit=START, method=METHOD, result={"scenarios": "nope"}, manifest={"files": None})

    gaps = _run([lane])

    assert [(g.kind, g.scenario) for g in gaps] == [
        ("lane-commit", None),
        ("lane-method", None),
        ("evidence-malformed", None),
        ("scenario-missing", "s-1"),
        ("scenario-missing", "s-2"),
    ]


def test_a_malformed_scenario_entry_is_skipped_and_its_artifacts_still_checked() -> None:
    entry = _entry(S1)
    entry["artifacts"] = [None, {"path": 3}, *entry["artifacts"]]
    lanes = [_lane([None, "s-2", entry, _entry(S2)], mismatches=[None, {"path": S1.after, "reason": "sha256"}])]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario) for g in gaps] == [("evidence-malformed", None), ("evidence-malformed", "s-1"), ("artifact-mismatch", "s-1")]


@pytest.mark.parametrize(
    "spoil",
    [
        lambda e: e.update(result=None),
        lambda e: e.update(result=3),
        lambda e: e.update(result=["verified"]),
        lambda e: e.update(result={"verified": True}),
        lambda e: e.update(result="Verified"),
        lambda e: e.update(id=None),
        lambda e: e.update(id=["s-1"]),
    ],
)
def test_a_malformed_scenario_entry_another_lane_covers_cannot_hide_its_mismatch(spoil) -> None:
    entry = _entry(S1)
    spoil(entry)
    lanes = [
        _lane([entry], mismatches=[{"path": S1.after, "reason": "sha256"}]),
        _lane([_entry(S1, "failed"), _entry(S2, "failed")], lane=2),
    ]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("evidence-malformed", None, 1)]


@pytest.mark.parametrize("scenarios", [None, "s-1", {"s-1": "verified"}, [None], ["s-1"]])
def test_a_malformed_scenario_list_another_lane_covers_yields_a_gap_instead_of_clean(scenarios: object) -> None:
    lanes = [
        _lane([], scenarios=scenarios, mismatches=[{"path": S1.after, "reason": "sha256"}]),
        _lane([_entry(S1, "failed"), _entry(S2, "failed")], lane=2),
    ]

    gaps = _run(lanes)

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("evidence-malformed", None, 1)]


def test_a_malformed_mismatch_list_and_scenario_list_share_one_lane_gap() -> None:
    lanes = [_lane([_entry(S1), _entry(S2)], scenarios=[_entry(S1), _entry(S2), None]), _lane([], lane=2)]
    lanes[0].manifest["mismatches"] = {"path": S1.after}

    gaps = _run(lanes)

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("evidence-malformed", None, 1)]
    assert "mismatches" in gaps[0].detail and "scenarios" in gaps[0].detail


def test_a_mismatch_list_turned_into_a_dict_yields_a_gap_instead_of_clean() -> None:
    lane = _lane([_entry(S1), _entry(S2)], mismatches=[{"path": S1.after, "reason": "sha256"}])
    assert [(g.kind, g.scenario, g.lane) for g in _run([lane])] == [("artifact-mismatch", "s-1", 1)]

    lane.manifest["mismatches"] = {"path": S1.after, "reason": "sha256"}
    gaps = _run([lane])

    assert gaps != "clean"
    assert ("evidence-malformed", None, 1) in [(g.kind, g.scenario, g.lane) for g in gaps]


ABSENT = object()


@pytest.mark.parametrize(
    ("mismatches", "readable"),
    [
        ({"path": S1.after, "reason": "sha256"}, []),
        (None, []),
        (ABSENT, []),
        (S1.after, []),
        ([None], []),
        ([{"path": 3}], []),
        ([{"path": 3}, {"path": S1.after, "reason": "sha256"}], [("artifact-mismatch", "s-1", 1)]),
    ],
    ids=["dict", "none", "absent", "string", "list-with-none", "list-with-int-path", "partly-readable"],
)
def test_a_malformed_mismatch_list_yields_one_evidence_malformed_gap_for_the_lane(mismatches: object, readable: list) -> None:
    lane = _lane([_entry(S1), _entry(S2)])
    if mismatches is ABSENT:
        del lane.manifest["mismatches"]
    else:
        lane.manifest["mismatches"] = mismatches

    gaps = _run([lane])

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("evidence-malformed", None, 1), *readable]


def test_a_manifest_that_is_not_a_mapping_yields_an_evidence_malformed_gap() -> None:
    lane = _lane([_entry(S1), _entry(S2)])
    lane = LaneEvidence(lane=1, commit=START, method=METHOD, result=lane.result, manifest=[lane.manifest])

    gaps = _run([lane])

    assert gaps != "clean"
    assert [(g.kind, g.scenario, g.lane) for g in gaps if g.kind == "evidence-malformed"] == [("evidence-malformed", None, 1)]


@pytest.mark.parametrize("artifacts", [{"path": S1.after}, None, [S1.after]], ids=["dict", "none", "list-with-string"])
def test_a_verified_scenario_with_malformed_artifacts_yields_an_evidence_malformed_gap_naming_it(artifacts: object) -> None:
    lane = _lane([_entry(S1), _entry(S2)])
    lane.result["scenarios"][0]["artifacts"] = artifacts

    gaps = _run([lane])

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("evidence-malformed", "s-1", 1)]


@pytest.mark.parametrize("artifacts", [{"path": S1.after}, None, [S1.after]], ids=["dict", "none", "list-with-string"])
def test_a_failed_scenario_with_malformed_artifacts_yields_no_gap(artifacts: object) -> None:
    lane = _lane([_entry(S1, "failed"), _entry(S2)])
    lane.result["scenarios"][0]["artifacts"] = artifacts

    assert _run([lane]) == "clean"


def test_a_scenario_marked_verified_twice_with_malformed_artifacts_yields_one_gap() -> None:
    lane = _lane([_entry(S1), _entry(S1), _entry(S2)])
    lane.result["scenarios"][0]["artifacts"] = None
    lane.result["scenarios"][1]["artifacts"] = None

    gaps = _run([lane])

    assert [(g.kind, g.scenario, g.lane) for g in gaps] == [("evidence-malformed", "s-1", 1)]


def test_the_audit_never_changes_a_result_or_manifest() -> None:
    lane = _lane([_entry(S1), _entry(S2)], mismatches=[{"path": S1.after, "reason": "sha256"}])
    before = (repr(lane.result), repr(lane.manifest))

    _run([lane], head="c" * 40)

    assert (repr(lane.result), repr(lane.manifest)) == before


def test_the_module_imports_nothing_that_does_io() -> None:
    tree = ast.parse(Path(__file__).resolve().parents[1].joinpath("lib", "qa_audit.py").read_text())
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(node.module or "")])
    }

    assert imported <= {"__future__", "collections", "dataclasses", "typing"}


BASE = "b" * 40
INTENT = freeze(CriteriaEvidence("4915", None, "issue", None, "", (Criterion("ac-1", "Show three lines"),), None, ("ac-1",)))
PASS = "the table shows three lines"
FAIL = "the table is empty"


def _proof(side, outcome, *, length=40, observed=None, base=BASE):
    number, commit = (1, START) if side == "head" else (2, base)
    entry = _entry(S1, outcome)
    entry["observed"] = observed or (FAIL if outcome == "failed" else PASS)
    if outcome == "failed":
        entry["cause"] = "product"
    content = entry["observed"].encode()
    digest = hashlib.sha256(content).hexdigest()
    for artifact in entry["artifacts"]:
        data = content if artifact["path"] == S1.pass_output else b"x"
        artifact.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    lane = _lane(
        [entry], lane=number, commit=commit[:length], base_commit=base[:length],
        kind="head" if side == "head" else "base-check", status="ISSUES" if outcome == "failed" else "PASS",
    )
    lane.manifest["files"] = [dict(item) for item in entry["artifacts"]]
    receipt = EvidenceReceipt(
        issue_key=INTENT.issue_key, intent_revision=INTENT.revision, requirement_id=INTENT.requirements[0].id,
        tested_head=commit, claim="Show three lines", observation=entry["observed"], environment="Chromium",
        kind="test-result", object_key=lane_prefix("o/shop", "run-1", number) + S1.pass_output,
        sha256=digest, expires_at=100,
    )
    return LaneProof(
        replace(lane, commit=commit), Check(True, "healthy"), Check(True, "loaded"), "books-v1", receipt,
    )


def _compare(head, base=None, *, new=False, current=START, now=99, fetch=None, base_commit=BASE):
    objects = {}
    for proof in (head, base):
        if proof and proof.receipt:
            prefix = lane_prefix("o/shop", "run-1", proof.evidence.lane)
            objects[prefix + S1.pass_output] = proof.receipt.observation.encode()
            objects[prefix + S1.after] = objects[prefix + S1.video] = b"x"
    return attribute_run_failure(
        S1, head, base, run=RunIdentity("o/shop", "run-1", START, base_commit, current),
        snapshot=INTENT, now=now, fetch=fetch or objects.get, new_journey=new,
    )


class TestComparableEvidence:
    @pytest.mark.parametrize("length", [40, 12, 7])
    def test_passing_base_attributes_failure_to_change(self, length):
        result = _compare(
            _proof("head", "failed", length=length), _proof("base", "verified", length=length), current=START[:length],
        )
        assert (result.cause, result.role, result.inconclusive) == ("product-defect", "builder", False)
        assert FAIL in result.observation and PASS in result.observation

    def test_shared_failure_is_pre_existing(self):
        result = _compare(_proof("head", "failed"), _proof("base", "failed"))
        assert (result.cause, result.role, result.inconclusive) == ("pre-existing", "product-owner", False)
        assert FAIL in result.observation and "base" in result.observation

    def test_new_journey_is_distinct_from_missing_base_evidence(self):
        head = _proof("head", "failed")
        new = _compare(head, new=True)
        missing = _compare(head)
        assert new.inconclusive and "new journey" in new.observation and FAIL in new.observation
        assert missing.inconclusive and "no base observation" in missing.observation
        assert "new journey" not in missing.observation


class TestUnverifiedEvidence:
    @pytest.mark.parametrize("current", ["c" * 40, START[:6], ""])
    def test_moved_or_insufficient_head(self, current):
        result = _compare(_proof("head", "failed"), _proof("base", "verified"), current=current)
        assert result.inconclusive and "current head" in result.observation

    def test_wrong_build_even_when_lane_and_manifest_agree(self):
        head = _proof("head", "failed")
        wrong = "c" * 40
        head.evidence.result["commit"] = head.evidence.manifest["commit"] = wrong
        head = replace(head, evidence=replace(head.evidence, commit=wrong), receipt=replace(head.receipt, tested_head=wrong))
        assert _compare(head, _proof("base", "verified")).inconclusive

    @pytest.mark.parametrize("fixture_id", ["books-v2", None])
    def test_different_or_missing_fixtures(self, fixture_id):
        base = replace(_proof("base", "verified"), fixture_id=fixture_id)
        result = _compare(_proof("head", "failed"), base)
        assert result.inconclusive and "fixture" in result.observation

    def test_expired_proof(self):
        result = _compare(_proof("head", "failed"), _proof("base", "verified"), now=100)
        assert result.inconclusive and "expired" in result.observation

    @pytest.mark.parametrize("side", ["head", "base"])
    @pytest.mark.parametrize("problem", ["missing", "mismatch", "stale-run", "wrong-lane", "wrong-base", "missing-receipt"])
    def test_invalid_proof_on_either_build(self, side, problem):
        proofs = {"head": _proof("head", "failed"), "base": _proof("base", "verified")}
        lane = proofs[side].evidence
        if problem == "missing":
            lane.manifest["files"].pop(0)
        elif problem == "mismatch":
            lane.manifest["mismatches"].append({"path": S1.after, "reason": "sha256"})
        elif problem == "stale-run":
            lane.result["run_id"] = lane.manifest["run_id"] = "old-run"
        elif problem == "wrong-lane":
            lane.manifest["lane"] = 3
        elif problem == "wrong-base":
            lane.result["base_commit"] = "c" * 40
        else:
            proofs[side] = replace(proofs[side], receipt=None)
        result = _compare(proofs["head"], proofs["base"])
        assert result.inconclusive and side in result.observation

    @pytest.mark.parametrize("content", [None, b"different bytes"])
    def test_receipt_must_resolve_to_the_artifact(self, content):
        result = _compare(_proof("head", "failed"), _proof("base", "verified"), fetch=lambda key: content)
        assert result.inconclusive

    @pytest.mark.parametrize("outcome", ["inconclusive", "needs-human", "failed"])
    def test_non_pass_or_unrelated_failure_cannot_establish_a_regression(self, outcome):
        base = _proof("base", outcome, observed="different observation")
        assert _compare(_proof("head", "failed"), base).inconclusive

    def test_prefix_shared_by_both_builds_is_ambiguous(self):
        base = START[:7] + "b" * 33
        head = _proof("head", "failed", base=base)
        head.evidence.result["commit"] = START[:7]
        previous = _proof("base", "verified", base=base)
        assert _compare(head, previous, base_commit=base).inconclusive
        head.evidence.result["commit"] = START[:8]
        assert _compare(head, previous, base_commit=base).cause == "product-defect"

    @pytest.mark.parametrize("changes", [
        {"tested_head": BASE}, {"intent_revision": "0" * 16}, {"environment": "Firefox"},
        {"object_key": "qa/shop/old-run/lane-1/s-1/pass.txt"}, {"observation": PASS},
    ])
    def test_unrelated_receipt(self, changes):
        head = _proof("head", "failed")
        head = replace(head, receipt=replace(head.receipt, **changes))
        assert _compare(head, _proof("base", "verified")).inconclusive

    @pytest.mark.parametrize("screenshot", [None, b"wrong image"])
    def test_manifest_alone_cannot_prove_a_missing_or_changed_screenshot(self, screenshot):
        def fetch(key):
            if key.endswith(S1.after):
                return screenshot
            if key.endswith(S1.video):
                return b"x"
            return FAIL.encode() if "lane-1" in key else PASS.encode()

        result = _compare(_proof("head", "failed"), _proof("base", "verified"), fetch=fetch)
        assert result.inconclusive and S1.after in result.observation

    def test_different_methods_even_when_each_lane_matches_its_brief(self):
        base = _proof("base", "verified")
        base.evidence.result["method"] = "other"
        base = replace(base, evidence=replace(base.evidence, method="other"))
        assert _compare(_proof("head", "failed"), base).inconclusive

    def test_failed_lane_still_needs_a_usable_fixture(self):
        head = replace(_proof("head", "failed"), fixture=Check(False, "load failed"))
        assert _compare(head, _proof("base", "verified")).inconclusive

    def test_duplicate_scenario_cannot_supply_a_convenient_outcome(self):
        base = _proof("base", "verified")
        base.evidence.result["scenarios"].append(_entry(S1, "failed"))
        assert _compare(_proof("head", "failed"), base).inconclusive
