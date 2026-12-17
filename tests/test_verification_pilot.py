from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from statistics import median

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verification_pilot.py"
_spec = importlib.util.spec_from_file_location("verification_pilot", SCRIPT)
pilot = importlib.util.module_from_spec(_spec)
sys.modules["verification_pilot"] = pilot
_spec.loader.exec_module(pilot)


def _freeze(bundle: dict) -> dict:
    return pilot.freeze(pilot.parse_bundle(bundle))


def _units(result: dict) -> dict[str, dict]:
    return {row["unit"]: row for row in result["units"]}


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = pilot.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _write(tmp_path: Path, bundle: dict) -> str:
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle))
    return str(path)


MUTATIONS = {
    "assignments": lambda b: b["assignments"][0].update(risk="high"),
    "exposure": lambda b: b["assignments"][0]["exposure"].update(reason="reset unconfirmed"),
    "pilot_bounds": lambda b: b["pilot_bounds"].update(end="2026-12-09T00:00:00Z"),
    "comparison_bounds": lambda b: b["comparison_bounds"].update(start="2026-10-02T00:00:00Z"),
    "cutoff": lambda b: b.update(cutoff="2026-12-21T00:00:00Z"),
    "maturity_window": lambda b: b.update(maturity_window_seconds=86400),
    "size_buckets": lambda b: b.update(size_buckets=[50, 400]),
    "exclusions": lambda b: b["exclusions"].append({"unit": "p-03", "reason": "duplicate assignment"}),
    "harm_thresholds": lambda b: b["harm_thresholds"].update(min_matched_pairs=11),
    "controls": lambda b: b["controls"].pop("stale-proof"),
}


def test_ac1_freeze_is_deterministic_and_digest_covers_every_field(capsys, tmp_path):
    base = _freeze(pilot.BUILTIN_BUNDLE)
    assert _freeze(copy.deepcopy(pilot.BUILTIN_BUNDLE)) == base
    assert set(base["protocol"]) >= {
        "assignments", "pilot_bounds", "comparison_bounds", "cutoff", "maturity_window_seconds",
        "exclusions", "harm_thresholds", "match_on", "size_buckets",
    }
    assert all("exposure" in row for row in base["protocol"]["assignments"])
    digests = {base["protocol_digest"]}
    for name, mutate in MUTATIONS.items():
        bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
        mutate(bundle)
        digest = _freeze(bundle)["protocol_digest"]
        assert digest not in digests, name
        digests.add(digest)
        code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle), "--digest", base["protocol_digest"])
        assert (code, out, err) == (2, "", "protocol-digest-mismatch\n"), name

    code, out, _ = _run(capsys, "freeze", "--bundle", "builtin", "--digest", base["protocol_digest"])
    assert code == 0 and json.loads(out)["protocol_digest"] == base["protocol_digest"]


def test_ac1_freeze_ignores_input_order():
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    bundle["assignments"].reverse()
    bundle["exclusions"].reverse()
    assert _freeze(bundle)["protocol_digest"] == _freeze(pilot.BUILTIN_BUNDLE)["protocol_digest"]


@pytest.mark.parametrize(("arm", "exposure", "head", "expected"), [
    ("pilot", None, None, "disabled"),
    ("pilot", {"stage": "requested", "reason": "no exploration lane"}, None, "offered"),
    ("pilot", {"stage": "eligible", "reason": "declined: fixture reset is not measured"}, None, "offered"),
    ("pilot", {"stage": "offered", "reason": "missing probe evidence"}, None, "offered"),
    ("pilot", {"stage": "executed", "reason": "reset unconfirmed"}, "a" * 40, "executed"),
    ("pilot", {"stage": "reset-confirmed", "reason": None}, "a" * 40, "executed"),
    ("pilot", {"stage": "eligible", "reason": "stale measurement (revision)"}, None, "contaminated"),
    ("pilot", {"stage": "eligible", "reason": "required proof changed during exploration"}, None, "contaminated"),
    ("pilot", {"stage": "offered", "reason": "exploration record disagrees with measurement"}, None, "contaminated"),
    ("pilot", {"stage": "offered", "reason": "artifact outside exploration"}, None, "contaminated"),
    ("pilot", {"stage": "reset-confirmed", "reason": None}, "b" * 40, "contaminated"),
    ("pilot", {"stage": "reset-confirmed", "reason": None}, None, "contaminated"),
    ("comparison", {"stage": "offered", "reason": "missing probe evidence"}, None, "contaminated"),
    ("pilot", {"stage": "offered", "reason": "malformed exploration record"}, None, "unknown"),
    ("pilot", {"stage": "shipped", "reason": None}, None, "unknown"),
    ("pilot", "missing", None, "unknown"),
    ("comparison", "missing", None, "unknown"),
])
def test_ac1_exposure_classes_are_distinct(arm, exposure, head, expected):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    row = next(r for r in bundle["assignments"] if r["arm"] == arm)
    row["head"] = "a" * 40
    if exposure == "missing":
        row.pop("exposure")
    else:
        row["exposure"] = {"stage": None, "reason": None, "head": None} if exposure is None else {**exposure, "head": head}
    assert _units(_freeze(bundle))[row["unit"]]["exposure"] == expected


def test_ac1_builtin_cohort_shows_every_exposure_class():
    result = _freeze(pilot.BUILTIN_BUNDLE)
    assert set(result["cohort"]["exposure"]["pilot"]) == set(pilot.EXPOSURE_CLASSES)
    assert all(row["exposure"] in pilot.EXPOSURE_CLASSES for row in result["units"])


def test_ac1_unfinished_assignments_are_retained():
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    for row in bundle["assignments"]:
        if row["arm"] == "pilot":
            row["finished_at"] = None
    result = _freeze(bundle)
    pilot_rows = [row for row in result["units"] if row["arm"] == "pilot"]
    assert len(pilot_rows) == sum(r["arm"] == "pilot" for r in bundle["assignments"])
    assert {row["finished"] for row in pilot_rows} == {False}
    assert result["cohort"]["assigned"]["pilot"] == result["cohort"]["unfinished"]["pilot"] == len(pilot_rows)


def _check_pairing(result: dict) -> None:
    units = _units(result)
    for u, row in units.items():
        if row["partner"] is None:
            assert row["match"] in ("unmatched", "ineligible", "excluded"), u
            continue
        partner = units[row["partner"]]
        assert row["match"] == partner["match"] == "matched", u
        assert partner["partner"] == u and {row["arm"], partner["arm"]} == {"pilot", "comparison"}
        assert (row if row["arm"] == "comparison" else partner)["exposure"] == "disabled"
        assert row["cell"] == partner["cell"]
    eligible = [row for row in units.values() if row["arm"] == "pilot" and not row["excluded"]]
    paired = [row["unit"] for row in eligible if row["partner"] is not None]
    assert result["cohort"]["match_coverage"] == {
        "eligible": len(eligible), "matched": len(paired),
        "unmatched": sorted(row["unit"] for row in eligible if row["partner"] is None),
    }


def test_ac1_match_coverage_shows_unmatched_units():
    result = _freeze(pilot.BUILTIN_BUNDLE)
    coverage = result["cohort"]["match_coverage"]
    assert coverage["unmatched"] and 0 < coverage["matched"] < coverage["eligible"]
    _check_pairing(result)


def _statuses(result: dict) -> list[tuple[str, str]]:
    return sorted((row["arm"], row["match"]) for row in result["units"])


def _rename(bundle: dict, old: str, new: str) -> dict:
    bundle = copy.deepcopy(bundle)
    for row in bundle["assignments"] + bundle["exclusions"]:
        if row["unit"] == old:
            row["unit"] = new
    bundle["controls"] = {name: new if unit == old else unit for name, unit in bundle["controls"].items()}
    return bundle


@pytest.mark.parametrize("name", ["unmatched", "matched", "excluded", "ineligible", "q-07"])
@pytest.mark.parametrize("unit", ["c-01", "c-03", "c-04", "c-05", "p-01", "p-03", "p-05", "p-06"])
def test_ac1_any_accepted_unit_id_keeps_pairing_and_coverage(unit, name):
    base = _freeze(pilot.BUILTIN_BUNDLE)
    result = _freeze(_rename(pilot.BUILTIN_BUNDLE, unit, name))
    _check_pairing(result)
    assert result["cohort"]["match_coverage"]["matched"] == base["cohort"]["match_coverage"]["matched"]
    renamed, original = _units(result)[name], _units(base)[unit]
    assert (renamed["arm"], renamed["exposure"], renamed["excluded"]) == (
        original["arm"], original["exposure"], original["excluded"],
    )
    assert _statuses(result) == _statuses(base)


def test_ac2_coverage_is_stable_across_reorder_and_replay():
    bundle = _rename(pilot.BUILTIN_BUNDLE, "c-01", "unmatched")
    base = _freeze(bundle)
    shuffled = copy.deepcopy(bundle)
    shuffled["assignments"].reverse()
    shuffled["exclusions"].reverse()
    assert _freeze(shuffled) == _freeze(copy.deepcopy(bundle)) == base


def test_ac1_contaminated_comparison_never_serves_as_a_match():
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    partners = {u: row["partner"] for u, row in _units(_freeze(bundle)).items()}
    comparison = next(r for r in bundle["assignments"] if r["arm"] == "comparison" and partners[r["unit"]])
    partner = partners[comparison["unit"]]
    comparison["exposure"] = {"stage": "offered", "reason": "missing probe evidence", "head": None}
    result = _freeze(bundle)
    units = _units(result)
    assert units[comparison["unit"]]["exposure"] == "contaminated"
    assert (units[comparison["unit"]]["match"], units[comparison["unit"]]["partner"]) == ("ineligible", None)
    assert comparison["unit"] not in {row["partner"] for row in units.values()}
    assert result["cohort"]["match_coverage"]["matched"] == _freeze(pilot.BUILTIN_BUNDLE)["cohort"]["match_coverage"]["matched"] - 1
    assert partner in {u for u, row in units.items() if row["arm"] == "pilot"}


def test_ac1_exclusions_are_listed_and_kept_out_of_matching():
    result = _freeze(pilot.BUILTIN_BUNDLE)
    excluded = [row for row in result["units"] if row["excluded"]]
    assert excluded and all((row["match"], row["partner"]) == ("excluded", None) for row in excluded)
    assert result["cohort"]["match_coverage"]["eligible"] == sum(
        row["arm"] == "pilot" and not row["excluded"] for row in result["units"]
    )


@pytest.mark.parametrize("mutate", [
    lambda b: b["assignments"][0].update(assigned_at="2026-12-20T00:00:00Z"),
    lambda b: b["comparison_bounds"].update(end="2026-11-02T00:00:00Z"),
    lambda b: b["exclusions"].append({"unit": "nope", "reason": "x"}),
    lambda b: b["exclusions"].append({"unit": "p-01", "reason": ""}),
    lambda b: b["assignments"].append(copy.deepcopy(b["assignments"][0])),
    lambda b: b["harm_thresholds"].pop("min_matched_pairs"),
    lambda b: b.update(maturity_window_seconds=-1),
    lambda b: b["assignments"][0].update(arm="both"),
    lambda b: b["controls"].update({"fresh-proof": "p-05"}),
    lambda b: b["controls"].update({"stale-proof": "c-01"}),
    lambda b: b["controls"].update({"stale-proof": "p-01"}),
    lambda b: b["controls"].update({"stale-proof": ["p-04"]}),
])
def test_ac1_invalid_bundle_is_refused(capsys, tmp_path, mutate):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    mutate(bundle)
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle))
    assert code == 2 and out == "" and err.startswith("invalid bundle")


@pytest.mark.parametrize("command", ["freeze", "report"])
def test_ac1_command_is_read_only(tmp_path, command):
    bundle = _write(tmp_path, pilot.BUILTIN_BUNDLE)
    env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    argv = [sys.executable, str(SCRIPT), command]
    if command == "report":
        argv.extend(["--digest", _freeze(pilot.BUILTIN_BUNDLE)["protocol_digest"]])
    runs = [
        subprocess.run([*argv, "--bundle", arg], cwd=tmp_path, env=env,
                       capture_output=True, text=True, check=True).stdout
        for arg in ("builtin", "builtin", bundle)
    ]
    assert runs[0] == runs[1] == runs[2]
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


def test_no_live_code_imports_the_pilot_reader():
    hits = [
        path for folder in ("lib", "bin", "scripts") for path in (ROOT / folder).rglob("*.py")
        if path != SCRIPT and "verification_pilot" in path.read_text(encoding="utf-8")
    ]
    assert hits == []


@pytest.mark.parametrize("sha", ["57296e1e5461cefdac2a1043b5fc37a25b03ead0", "a6411b75f0c1d2e3f4a5b6c7d8e9f00112233445"])
def test_ac1_real_commit_heads_freeze_bound(capsys, tmp_path, sha):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    row = next(r for r in bundle["assignments"] if r["unit"] == "p-01")
    row["head"] = row["exposure"]["head"] = sha
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle))
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert _units(result)["p-01"]["exposure"] == "executed"
    frozen = next(a for a in result["protocol"]["assignments"] if a["unit"] == "p-01")
    assert frozen["head"] == frozen["exposure"]["head"]
    assert frozen["head"].replace(":", "") == sha
    row["exposure"]["head"] = "b" * 40
    assert _units(_freeze(bundle))["p-01"]["exposure"] == "contaminated"


def test_ac1_subsecond_bounds_keep_their_precision(capsys, tmp_path):
    base = _freeze(pilot.BUILTIN_BUNDLE)["protocol_digest"]
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    bundle["pilot_bounds"]["end"] = "2026-12-01T00:00:00.500Z"
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle), "--digest", base)
    assert (code, out, err) == (2, "", "protocol-digest-mismatch\n")
    bundle["assignments"][0].update(assigned_at="2026-12-01T00:00:00.250Z", finished_at=None)
    protocol = _freeze(bundle)["protocol"]
    assert protocol["pilot_bounds"]["end"] == "2026-12-01T00:00:00.500000Z"
    assert "2026-12-01T00:00:00.250000Z" in {a["assigned_at"] for a in protocol["assignments"]}
    bundle["assignments"][0]["assigned_at"] = "2026-12-01T00:00:00.500Z"
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle))
    assert code == 2 and out == "" and "outside the pilot bounds" in err


@pytest.mark.parametrize("stamp", [
    "2026-11-03T10:00:00.1234567Z", "2026-11-03T10:00:00.000000001+00:00",
    "2026-11-03T10:00:00,1234567Z", "2026-11-03T10:00:00,000000001+00:00",
])
def test_ac1_unsupported_timestamp_precision_is_refused(capsys, tmp_path, stamp):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    bundle["assignments"][0]["assigned_at"] = stamp
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle))
    assert code == 2 and out == "" and err.startswith("invalid bundle")


@pytest.mark.parametrize("separator", [".", ","])
def test_ac1_overprecise_bound_and_finish_are_refused_for_either_separator(capsys, tmp_path, separator):
    base = _freeze(pilot.BUILTIN_BUNDLE)["protocol_digest"]
    bounds = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    bounds["pilot_bounds"]["end"] = f"2026-12-01T00:00:00{separator}0000001Z"
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bounds), "--digest", base)
    assert (code, out, err) == (2, "", "invalid bundle: pilot_bounds.end is finer than microseconds\n")
    finish = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    next(r for r in finish["assignments"] if r["unit"] == "p-05")["finished_at"] = (
        f"2026-12-15T00:00:00{separator}0000001Z"
    )
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, finish))
    assert (code, out) == (2, "") and "finished_at is finer than microseconds" in err


def test_ac1_work_finished_after_cutoff_counts_as_unfinished():
    base = _freeze(pilot.BUILTIN_BUNDLE)
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    row = next(r for r in bundle["assignments"] if r["unit"] == "p-05")
    row["finished_at"] = "2026-12-16T00:00:00Z"
    result = _freeze(bundle)
    assert _units(result)["p-05"]["finished"] is False
    assert result["cohort"]["unfinished"] == base["cohort"]["unfinished"]
    row["finished_at"] = bundle["cutoff"]
    assert _units(_freeze(bundle))["p-05"]["finished"] is True


def _report(capsys, tmp_path, bundle=None):
    source = "builtin" if bundle is None else _write(tmp_path, bundle)
    digest = _freeze(pilot.BUILTIN_BUNDLE if bundle is None else bundle)["protocol_digest"]
    code, out, err = _run(capsys, "report", "--bundle", source, "--digest", digest)
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert result["protocol_digest"] == digest
    return result


def test_ac2_reports_every_measure_on_the_fixed_fixture(capsys, tmp_path):
    result = _report(capsys, tmp_path)
    assert result["rollout"] == "none"
    _check_pairing(result)
    assert result["cohort"] == _freeze(pilot.BUILTIN_BUNDLE)["cohort"]
    arm = result["matched"]["pilot"]
    assert arm["verified_delivery"] == {
        "verified": 2, "failed": 0, "pending": 0, "missing_proof": 1,
        "observed": 2, "expected": 3, "verified_fraction_of_assigned": 2 / 3,
    }
    assert arm["first_pass_acceptance"] == {
        "numerator": 1, "denominator": 2, "rate": 0.5, "observed": 2, "expected": 3,
    }
    assert arm["detection_stage"] == {
        "counts": {"pilot": 1, "review": 2, "required-qa": 0, "post-merge": 0, "undetected": 0, "unknown": 0},
        "observed": 3, "expected": 3,
    }
    assert arm["false_blocks"] == {
        "numerator": 1, "denominator": 2, "rate": 0.5, "observed": 3, "expected": 3,
    }
    assert arm["no_result_seconds"] == {"observed": 3, "expected": 3, "known_total": 70, "total": 70, "p50": 10}
    assert arm["interventions"]["total"] == 3
    assert arm["escapes"]["rate"] == 0
    assert arm["cost_usd"]["total"] == 12 and arm["cost_usd"]["per_verified"] == 6
    comparison = result["matched"]["comparison"]
    assert comparison["verified_delivery"]["verified_fraction_of_assigned"] == 1 / 3
    assert comparison["escapes"]["rate"] == 0.5
    assert comparison["cost_usd"]["per_verified"] == 9
    units = _units(result)
    assert units["c-02"]["delivery"] == "failed" and units["c-02"]["escaped"]
    assert units["p-05"]["delivery"] == "pending"
    assert result["eligible"]["pilot"]["verified_delivery"]["expected"] == 5


def test_ac2_missing_measures_stay_null_with_coverage(capsys, tmp_path):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    frozen = _freeze(bundle)
    for unit in ("p-01", "p-02", "p-03"):
        bundle["observations"][unit].update(lane=None, ruling=None, interventions=None, first_review_verdict=None)
    bundle["observations"]["p-01"]["cost_usd"] = None
    assert _freeze(bundle) == frozen
    result = _report(capsys, tmp_path, bundle)
    row = _units(result)["p-01"]
    for field in ("cost_usd", "interventions", "no_result_seconds", "false_block", "first_pass"):
        assert row[field] is None
    arm = result["matched"]["pilot"]
    assert arm["cost_usd"] == {"observed": 2, "expected": 3, "known_total": 9, "total": None, "per_verified": None}
    for field in ("no_result_seconds", "interventions", "false_blocks", "first_pass_acceptance"):
        assert (arm[field]["observed"], arm[field]["expected"]) == (0, 3)
        assert all(value is None for key, value in arm[field].items() if key not in ("observed", "expected", "denominator"))

    del bundle["observations"]
    empty = _report(capsys, tmp_path, bundle)["matched"]["pilot"]
    assert empty["cost_usd"]["known_total"] is None
    assert empty["escapes"]["rate"] is None
    assert empty["verified_delivery"]["missing_proof"] == 3


def test_ac2_totals_replicate_from_unit_rows(capsys, tmp_path):
    result = _report(capsys, tmp_path)
    for scope, included in (("matched", {"matched"}), ("eligible", {"matched", "unmatched"})):
        for arm, totals in result[scope].items():
            rows = [u for u in result["units"] if u["arm"] == arm and u["match"] in included]
            assert len(rows) == (3 if scope == "matched" else {"comparison": 4, "pilot": 5}[arm])
            assert all(metric["expected"] == len(rows) for metric in totals.values())
            delivery = totals["verified_delivery"]
            outcomes = [u["delivery"] for u in rows]
            for state in ("verified", "failed", "pending", "missing_proof"):
                assert delivery[state] == outcomes.count(state)
            verified = outcomes.count("verified")
            assert delivery["observed"] == verified + outcomes.count("failed")
            assert delivery["verified_fraction_of_assigned"] == verified / len(rows)
            stages = [u["detection_stage"] or "unknown" for u in rows]
            assert totals["detection_stage"]["observed"] == len(rows) - stages.count("unknown")
            for stage, count in totals["detection_stage"]["counts"].items():
                assert count == stages.count(stage)
            for name, key in (("first_pass_acceptance", "first_pass"), ("false_blocks", "false_block"),
                              ("escapes", "escaped")):
                values = [u[key] for u in rows if u[key] is not None]
                observed = len(values)
                if key == "false_block":
                    judged = [u for u in rows if u["decision"] and u["ruling"]]
                    observed = len(judged)
                    assert values == [u["decision"] == "block" for u in judged if u["ruling"] == "approve"]
                assert totals[name]["observed"] == observed
                assert totals[name]["denominator"] == len(values)
                assert totals[name]["numerator"] == sum(values)
                assert totals[name]["rate"] == sum(values) / len(values)
            for key in ("cost_usd", "interventions", "no_result_seconds"):
                values = [u[key] for u in rows if u[key] is not None]
                assert totals[key]["observed"] == len(values)
                assert totals[key]["known_total"] == sum(values)
                total = sum(values) if len(values) == len(rows) else None
                assert totals[key]["total"] == total
                if key == "no_result_seconds":
                    assert totals[key]["p50"] == median(values)
                if key == "cost_usd":
                    assert totals[key]["per_verified"] == (total / verified if total is not None else None)


def test_ac2_report_requires_frozen_protocol_and_bound_proof(capsys, tmp_path):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    digest = _freeze(bundle)["protocol_digest"]
    assert _run(capsys, "report") == (2, "", "protocol-digest-mismatch\n")
    bundle["assignments"][0]["head"] = "2" * 40
    assert _run(capsys, "report", "--bundle", _write(tmp_path, bundle), "--digest", digest) == (
        2, "", "protocol-digest-mismatch\n",
    )
    assert _units(_report(capsys, tmp_path, bundle))["p-01"]["delivery"] == "missing_proof"
    bundle["maturity_window_seconds"] = 90 * 86400
    row = _units(_report(capsys, tmp_path, bundle))["p-02"]
    assert row["delivery"] == "pending" and row["escaped"] is None


@pytest.mark.parametrize("window, delivery, pending, missing", [
    (86401, "pending", 1, 1),
    (86400, "missing_proof", 0, 2),
])
def test_ac2_observing_release_at_maturity_boundary(capsys, tmp_path, window, delivery, pending, missing):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    bundle["maturity_window_seconds"] = window
    bundle["observations"]["p-01"]["release"] = {"status": "observing", "observed_at": "2026-11-05T10:00:00Z"}
    result = _report(capsys, tmp_path, bundle)
    row = _units(result)["p-01"]
    assert row["delivery"] == delivery and row["escaped"] is None
    counts = result["matched"]["pilot"]["verified_delivery"]
    assert (counts["pending"], counts["missing_proof"]) == (pending, missing)


def test_ac2_output_exports_no_raw_tickets_or_recordings(capsys, tmp_path):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    private = "private-ticket-123"
    bundle["exclusions"][0]["reason"] = private
    bundle["assignments"][0]["exposure"]["reason"] = "/tmp/recording.webm"
    bundle["assignments"][0]["journey"] = "private journey title"
    bundle["observations"]["p-01"]["integrated"]["receipt"]["object_key"] = "qa/private.mp4"
    bundle["observations"]["p-01"]["ruling"]["source"] = "https://example.org/private"
    result = _report(capsys, tmp_path, bundle)
    text = json.dumps(result)
    assert pilot.redact(text) == text
    assert "protocol" not in result
    for secret in (private, "recording", "private", "https:", "maxharris1/factory", "work_key", "object_key", "receipt"):
        assert secret not in text
    bundle["assignments"].reverse()
    assert _report(capsys, tmp_path, bundle) == result


def test_ac2_unverified_receipts_and_unknown_verdicts_cannot_score(capsys, tmp_path):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    first = bundle["observations"]["p-01"]
    first["integrated"]["verification"] = "digest-mismatch"
    first.update(first_review_verdict="unknown", detection_stage="unknown", decision=None)
    second = bundle["observations"]["p-02"]
    second["integrated"]["passed"] = False
    second["ruling"]["defects"] = ["adjacent label"]
    result = _report(capsys, tmp_path, bundle)
    units = _units(result)
    assert units["p-01"]["delivery"] == "missing_proof"
    assert units["p-01"]["first_pass"] is units["p-01"]["detection_stage"] is None
    assert units["p-02"]["delivery"] == "failed" and units["p-02"]["false_block"] is None
    matched = result["matched"]["pilot"]
    assert matched["cost_usd"]["total"] == 12 and matched["cost_usd"]["per_verified"] is None
    assert matched["false_blocks"] == {
        "observed": 2, "expected": 3, "numerator": None, "denominator": 0, "rate": None,
    }


def test_ac2_empty_matches_keep_eligible_work_and_null_rates(capsys, tmp_path):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    for assignment in bundle["assignments"]:
        if assignment["arm"] == "pilot":
            assignment["harness"] = "other"
    result = _report(capsys, tmp_path, bundle)
    assert result["eligible"]["pilot"]["verified_delivery"]["verified"] == 2
    for totals in result["matched"].values():
        assert all(metric["expected"] == metric["observed"] == 0 for metric in totals.values())
        assert totals["verified_delivery"]["verified_fraction_of_assigned"] is None
        assert totals["cost_usd"]["per_verified"] is totals["no_result_seconds"]["p50"] is None


@pytest.mark.parametrize("invalid", [
    {"detection_stage": "private-recording.webm"}, {"lane": {"unknown_seconds": -1}},
    {"cost_usd": False}, {"ruling": {"source": "fixture", "requirement_met": "false"}},
    {"interventions": {"duplicate": "2025-10-11T10:00:00Z"}},
])
def test_ac2_rejects_invalid_observations_without_echo(capsys, tmp_path, invalid):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    bundle["observations"]["p-01"].update(invalid)
    code, out, err = _run(capsys, "report", "--bundle", _write(tmp_path, bundle),
                          "--digest", _freeze(bundle)["protocol_digest"])
    assert code == 2 and not out and "private" not in err


def test_ac2_only_scores_evidence_in_the_observation_window(capsys, tmp_path):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    later = "2026-12-16T00:00:00Z"
    bundle["observations"]["p-01"]["release"]["observed_at"] = later
    bundle["observations"]["p-02"]["interventions"]["late"] = later
    bundle["observations"]["c-02"]["release"]["observed_at"] = "2026-10-20T10:00:00Z"
    result = _report(capsys, tmp_path, bundle)
    assert result["cutoff"] == bundle["cutoff"]
    assert result["maturity_window_seconds"] == bundle["maturity_window_seconds"]
    units = _units(result)
    assert units["p-02"]["interventions"] == 2
    for unit in ("p-01", "c-02"):
        assert units[unit]["delivery"] == "missing_proof"
        assert units[unit]["escaped"] is None


CONTROL_FAILURES = {
    "repaired-layout": lambda b: b["observations"]["p-01"].update(decision="block"),
    "broken-adjacent-label": lambda b: b["observations"]["p-03"].update(detection_stage="post-merge"),
    "stale-proof": lambda b: next(r for r in b["assignments"] if r["unit"] == "p-04").update(
        exposure={"stage": "reset-confirmed", "reason": None, "head": "1" * 40},
    ),
    "unavailable-reset": lambda b: next(r for r in b["assignments"] if r["unit"] == "p-02").update(
        exposure={"stage": "executed", "reason": None, "head": "1" * 40},
    ),
}


def test_ac3_builtin_pilot_is_too_small_and_names_the_next_measurement(capsys, tmp_path):
    result = _report(capsys, tmp_path)
    verdict = result["verdict"]
    assert {c["result"] for c in verdict["controls"].values()} == {"passed"}
    assert verdict["decision"] == "inconclusive"
    assert verdict["next_missing"] == "executed pilot units 1 of 10"
    assert verdict["reasons"] == [
        "executed pilot units 1 of 10", "matched pairs 3 of 10",
        "matured pilot units 2 of 10", "matured comparison units 3 of 10",
    ]
    assert result["rollout"] == "none"


@pytest.mark.parametrize("control", pilot.CONTROLS)
@pytest.mark.parametrize("how", ["undeclared", "excluded", "failed"])
def test_ac3_each_missing_or_failed_control_blocks(capsys, tmp_path, control, how):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    unit = bundle["controls"][control]
    if how == "undeclared":
        del bundle["controls"][control]
    elif how == "excluded":
        bundle["exclusions"].append({"unit": unit, "reason": "control withdrawn"})
    else:
        CONTROL_FAILURES[control](bundle)
    result = _report(capsys, tmp_path, bundle)
    state = "failed" if how == "failed" else "missing"
    verdict = result["verdict"]
    assert verdict["decision"] == "blocked"
    assert verdict["reasons"] == [f"control {control} {state}"]
    assert verdict["controls"][control]["result"] == state
    assert result["rollout"] == "none"


def _sufficient(bundle: dict) -> dict:
    bundle = copy.deepcopy(bundle)
    bundle["harm_thresholds"].update(min_executed_pilot_units=1, min_matched_pairs=3, min_matured_units=2)
    bundle["observations"]["p-02"].update(decision="approve", interventions={})
    bundle["observations"]["p-03"]["interventions"] = {}
    bundle["observations"]["c-02"]["release"] = {"status": "clean", "observed_at": "2026-10-20T10:00:00Z"}
    return bundle


HARMS = {
    "max_escape_delta": lambda o: o["p-02"].update(release={"status": "escaped", "observed_at": "2026-11-07T10:00:00Z"}),
    "max_false_block_delta": lambda o: o["p-02"].update(decision="block"),
    "max_intervention_delta": lambda o: o["p-02"].update(interventions={"retry": "2026-11-05T12:00:00Z", "rerun": "2026-11-05T13:00:00Z"}),
}


def test_ac3_sufficient_harmless_pilot_only_supports_a_manual_decision(capsys, tmp_path):
    result = _report(capsys, tmp_path, _sufficient(pilot.BUILTIN_BUNDLE))
    assert result["verdict"]["decision"] == "supports-wider-trial"
    assert result["verdict"]["reasons"] == [] and result["verdict"]["next_missing"] is None
    assert result["rollout"] == "none"


@pytest.mark.parametrize("threshold", HARMS)
def test_ac3_faster_but_harmful_variant_is_rejected(capsys, tmp_path, threshold):
    bundle = _sufficient(pilot.BUILTIN_BUNDLE)
    HARMS[threshold](bundle["observations"])
    for unit in ("p-01", "p-02", "p-03"):
        bundle["observations"][unit]["lane"] = {"unknown_seconds": 0}
    result = _report(capsys, tmp_path, bundle)
    matched = result["matched"]
    assert matched["pilot"]["no_result_seconds"]["p50"] < matched["comparison"]["no_result_seconds"]["p50"]
    verdict = result["verdict"]
    assert verdict["decision"] == "rejected"
    assert [reason.split()[0] for reason in verdict["reasons"]] == [threshold]
    assert result["rollout"] == "none"


@pytest.mark.parametrize("mutate, missing", [
    (lambda b: b.pop("observations"), "control repaired-layout unobserved"),
    (lambda b: b["observations"]["p-01"].pop("release"), "matured pilot units 1 of 2"),
    (lambda b: b.update(maturity_window_seconds=60 * 86400), "control broken-adjacent-label unobserved"),
    (lambda b: next(r for r in b["assignments"] if r["unit"] == "p-03").update(finished_at=None),
     "control broken-adjacent-label unobserved"),
    (lambda b: b["observations"]["c-01"].update(ruling=None), "comparison false-block measure unobserved"),
    (lambda b: next(r for r in b["assignments"] if r["unit"] == "p-04").update(
        exposure={"stage": "reset-confirmed", "reason": None, "head": None}), "control stale-proof unobserved"),
    (lambda b: next(r for r in b["assignments"] if r["unit"] == "p-04").update(
        head=None, exposure={"stage": "reset-confirmed", "reason": None, "head": "2" * 40}),
     "control stale-proof unobserved"),
])
def test_ac3_small_or_unobserved_pilot_is_inconclusive(capsys, tmp_path, mutate, missing):
    bundle = _sufficient(pilot.BUILTIN_BUNDLE)
    HARMS["max_escape_delta"](bundle["observations"])
    mutate(bundle)
    result = _report(capsys, tmp_path, bundle)
    verdict = result["verdict"]
    assert verdict["decision"] == "inconclusive"
    assert verdict["next_missing"] == missing == verdict["reasons"][0]
    assert result["rollout"] == "none"


def _exposure(unit: str, stage: str, reason: str | None, head: str | None = None):
    return lambda b: next(r for r in b["assignments"] if r["unit"] == unit).update(
        exposure={"stage": stage, "reason": reason, "head": head},
    )


@pytest.mark.parametrize("control, mutate", [
    ("unavailable-reset", _exposure("p-02", "offered", "missing probe evidence")),
    ("unavailable-reset", _exposure("p-02", "eligible", "declined: no complete environment manifest")),
    ("stale-proof", _exposure("p-04", "offered", "artifact outside exploration")),
    ("stale-proof", _exposure("p-04", "offered", "exploration record disagrees with measurement")),
])
def test_ac3_control_with_another_reason_in_the_same_class_fails(capsys, tmp_path, control, mutate):
    bundle = _sufficient(pilot.BUILTIN_BUNDLE)
    mutate(bundle)
    verdict = _report(capsys, tmp_path, bundle)["verdict"]
    assert verdict["controls"][control]["result"] == "failed"
    assert verdict["decision"] == "blocked"
    assert verdict["reasons"] == [f"control {control} failed"]


@pytest.mark.parametrize("mutate", [
    _exposure("p-04", "eligible", "required proof changed during exploration"),
    _exposure("p-04", "executed", "reset unconfirmed", "2" * 40),
    _exposure("p-02", "requested", "declined: fixture reset is not measured"),
])
def test_ac3_named_control_conditions_still_pass(capsys, tmp_path, mutate):
    bundle = _sufficient(pilot.BUILTIN_BUNDLE)
    mutate(bundle)
    verdict = _report(capsys, tmp_path, bundle)["verdict"]
    assert {c["result"] for c in verdict["controls"].values()} == {"passed"}
    assert verdict["decision"] == "supports-wider-trial"


def test_ac3_unknown_escape_on_the_broken_label_control_is_unobserved(capsys, tmp_path):
    bundle = _sufficient(pilot.BUILTIN_BUNDLE)
    del bundle["observations"]["p-03"]["release"]
    result = _report(capsys, tmp_path, bundle)
    assert _units(result)["p-03"]["escaped"] is None
    verdict = result["verdict"]
    assert verdict["controls"]["broken-adjacent-label"]["result"] == "unobserved"
    assert verdict["decision"] == "inconclusive"
    assert verdict["next_missing"] == "control broken-adjacent-label unobserved"
    assert result["rollout"] == "none"
