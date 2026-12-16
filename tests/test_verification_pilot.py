from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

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


def test_ac1_match_coverage_shows_unmatched_units():
    result = _freeze(pilot.BUILTIN_BUNDLE)
    coverage = result["cohort"]["match_coverage"]
    units = _units(result)
    unmatched = [u for u, row in units.items() if row["arm"] == "pilot" and row["match"] == "unmatched"]
    assert unmatched and coverage["unmatched"] == sorted(unmatched)
    assert coverage["eligible"] == coverage["matched"] + len(unmatched)
    assert 0 < coverage["matched"] < coverage["eligible"]
    for u, row in units.items():
        if row["match"] not in ("unmatched", "ineligible", "excluded"):
            partner = units[row["match"]]
            assert partner["match"] == u and {row["arm"], partner["arm"]} == {"pilot", "comparison"}
            assert (row if row["arm"] == "comparison" else partner)["exposure"] == "disabled"
            assert row["cell"] == partner["cell"]


def test_ac1_contaminated_comparison_never_serves_as_a_match():
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    matched = {u: row["match"] for u, row in _units(_freeze(bundle)).items()}
    comparison = next(r for r in bundle["assignments"] if r["arm"] == "comparison" and matched[r["unit"]] != "unmatched")
    partner = matched[comparison["unit"]]
    comparison["exposure"] = {"stage": "offered", "reason": "missing probe evidence", "head": None}
    result = _freeze(bundle)
    units = _units(result)
    assert units[comparison["unit"]]["exposure"] == "contaminated"
    assert units[comparison["unit"]]["match"] == "ineligible"
    assert comparison["unit"] not in {row["match"] for row in units.values()}
    assert result["cohort"]["match_coverage"]["matched"] == _freeze(pilot.BUILTIN_BUNDLE)["cohort"]["match_coverage"]["matched"] - 1
    assert partner in {u for u, row in units.items() if row["arm"] == "pilot"}


def test_ac1_exclusions_are_listed_and_kept_out_of_matching():
    result = _freeze(pilot.BUILTIN_BUNDLE)
    excluded = [row for row in result["units"] if row["excluded"]]
    assert excluded and all(row["match"] == "excluded" for row in excluded)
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
])
def test_ac1_invalid_bundle_is_refused(capsys, tmp_path, mutate):
    bundle = copy.deepcopy(pilot.BUILTIN_BUNDLE)
    mutate(bundle)
    code, out, err = _run(capsys, "freeze", "--bundle", _write(tmp_path, bundle))
    assert code == 2 and out == "" and err.startswith("invalid bundle")


def test_ac1_command_is_read_only(tmp_path):
    bundle = _write(tmp_path, pilot.BUILTIN_BUNDLE)
    env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    runs = [
        subprocess.run([sys.executable, str(SCRIPT), "freeze", "--bundle", arg], cwd=tmp_path, env=env,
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
