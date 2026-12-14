from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lib import cli
from lib.experiment_spec import parse_experiment_spec

ROOT = Path(__file__).resolve().parents[1]
HEAD_A = "a" * 40
HEAD_B = "b" * 40
BASE_SHA = "1" * 40
MOVED_SHA = "c" * 40


def _run_orch(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("ORCH_DB", None)
    return subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), *args],
        cwd=cwd or ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def _spec_dict(
    *,
    mode: str = "off",
    min_units: int = 5,
    extra_safety: list[dict] | None = None,
    stop_conditions: list[dict] | None = None,
) -> dict:
    safety = [
        {"metric": "escaped_defect_rate", "comparator": "max_increase", "threshold": 0.0, "required": True},
        {"metric": "missing_mandatory_proof_count", "comparator": "max", "threshold": 0.0, "required": True},
    ]
    if extra_safety:
        safety.extend(extra_safety)
    stops = (
        stop_conditions
        if stop_conditions is not None
        else [
            {
                "name": "halt-on-escaped-defect",
                "metric": "escaped_defect_rate",
                "comparator": "gt",
                "threshold": 0.1,
                "action": "rollback",
            }
        ]
    )
    return {
        "schema_version": 1,
        "experiment_id": "exp-release-r5",
        "description": "Compare builder prompt v2 against pinned baseline v1",
        "mode": mode,
        "baseline": {
            "name": "builder-prompt",
            "version": "1.0.0",
            "ref": "git:abc1111",
            "sha256": "a" * 64,
        },
        "treatment": {
            "name": "builder-prompt",
            "version": "2.0.0",
            "ref": "git:def2222",
            "sha256": "b" * 64,
        },
        "eligibility": {
            "include_repos": ["acme/app"],
            "risks": ["low"],
            "ticket_types": ["feature", "bug-fix"],
        },
        "allocation_unit": "parent",
        "sample_rule": {
            "sample_rate": 0.5,
            "treatment_share": 0.5,
            "salt": "release-r5",
            "min_units_per_arm": min_units,
        },
        "primary_outcome": {
            "metric": "first_review_approval_rate",
            "direction": "higher",
            "minimum_effect": 0.1,
            "maturity_window_hours": 72.0,
            "unit": "ratio",
        },
        "safety_metrics": safety,
        "limits": {
            "max_units": 50,
            "max_duration_days": 14,
            "max_budget_usd": 25.0,
            "max_shadow_samples": 100,
        },
        "stop_conditions": stops,
        "rollback": {
            "target": {
                "name": "builder-prompt",
                "version": "1.0.0",
                "ref": "git:abc1111",
                "sha256": "a" * 64,
            },
            "procedure": "Set mode to off and pin builder-prompt back to 1.0.0",
        },
    }


def _pairs_fixture() -> list[dict]:
    rows = {
        "feature": [(0, 1), (0, 1), (1, 1), (0, 1), (1, 1), (0, 1)],
        "bug-fix": [(0, 1), (1, 1), (0, 1), (1, 1)],
    }
    pairs: list[dict] = []
    for work_type, values in rows.items():
        for idx, (before, after) in enumerate(values):
            work_id = f"acme/app#{work_type}-{idx}"
            pairs.append(
                {
                    "id": work_id,
                    "baseline": {
                        "project": "acme/app",
                        "work_id": work_id,
                        "work_type": work_type,
                        "observed_hours": 96,
                        "outcomes": {
                            "first_review_approval_rate": before,
                            "escaped_defect_rate": 0.0,
                            "missing_mandatory_proof_count": 0.0,
                        },
                    },
                    "treatment": {
                        "project": "acme/app",
                        "work_id": work_id,
                        "work_type": work_type,
                        "observed_hours": 96,
                        "outcomes": {
                            "first_review_approval_rate": after,
                            "escaped_defect_rate": 0.0,
                            "missing_mandatory_proof_count": 0.0,
                        },
                    },
                }
            )
    return pairs


def _attribution_fixture(*, treatment_false_pass: bool = False, include_trace: str | None = None) -> dict:
    def _run(run_id: str, head: str, result: str, scenario_val: object) -> dict:
        return {
            "identity": {
                "repo": "acme/app",
                "run_id": run_id,
                "head": head,
                "base_commit": BASE_SHA,
                "current_head": head,
            },
            "runner": "codex",
            "result": result,
            "scenarios": {"checkout": scenario_val},
            "audit": "clean",
        }

    def _ruling(run_id: str, head: str, result: str | None, cause: str) -> dict:
        return {
            "identity": {
                "repo": "acme/app",
                "run_id": run_id,
                "head": head,
                "base_commit": BASE_SHA,
                "current_head": head,
            },
            "ruled_by": "operator-1",
            "result": result,
            "scenarios": {"checkout": cause},
        }

    defect = {"cause": "product-defect", "role": "builder", "observation": include_trace or "trace-redacted"}
    return {
        "baseline": {
            "runs": [
                _run("b1", HEAD_A, "PASS", "verified"),
                _run("b2", HEAD_A, "PASS", "verified"),
                _run("b3", HEAD_A, "FAIL", defect),
                _run("b4", HEAD_A, "FAIL", defect),
            ],
            "rulings": [
                _ruling("b1", HEAD_A, "PASS", "verified"),
                _ruling("b2", HEAD_A, "FAIL", "product-defect"),
                _ruling("b3", HEAD_A, "FAIL", "product-defect"),
            ],
        },
        "treatment": {
            "runs": [
                _run("t1", HEAD_B, "PASS", "verified"),
                _run("t2", HEAD_B, "PASS", "verified"),
                _run("t3", HEAD_B, "FAIL", defect),
            ],
            "rulings": [
                _ruling("t1", HEAD_B, "FAIL" if treatment_false_pass else "PASS", "product-defect" if treatment_false_pass else "verified"),
                _ruling("t2", HEAD_B, "PASS", "verified"),
                _ruling("t3", HEAD_B, "FAIL", "product-defect"),
            ],
        },
    }


def _recovery_fixture(*, treatment_human_decisions: int = 0) -> dict:
    treatment = [
        {"id": "t1", "kind": "attempt", "repo": "acme/app", "ticket": "10", "job": "tj1", "head": HEAD_B, "status": "failed", "cause": "flaky-ci", "at": 0},
        {"id": "t2", "kind": "attempt", "repo": "acme/app", "ticket": "10", "job": "tj2", "head": HEAD_B, "status": "passed", "cause": "flaky-ci", "at": 120},
        {"id": "t3", "kind": "attempt", "repo": "acme/app", "ticket": "11", "job": "tj3", "head": HEAD_B, "status": "passed", "cause": "clean", "at": 200},
    ]
    for i in range(treatment_human_decisions):
        treatment.append(
            {"id": f"th{i}", "kind": "human-decision", "repo": "acme/app", "ticket": "10", "cause": "flaky-ci", "at": 50 + i}
        )
    return {
        "baseline": [
            {"id": "b1", "kind": "attempt", "repo": "acme/app", "ticket": "1", "job": "bj1", "head": HEAD_A, "status": "failed", "cause": "flaky-ci", "at": 0},
            {"id": "b2", "kind": "attempt", "repo": "acme/app", "ticket": "1", "job": "bj2", "head": HEAD_A, "status": "failed", "cause": "flaky-ci", "at": 60},
            {"id": "b3", "kind": "attempt", "repo": "acme/app", "ticket": "1", "job": "bj3", "head": HEAD_A, "status": "passed", "cause": "flaky-ci", "at": 300},
            {"id": "b4", "kind": "human-decision", "repo": "acme/app", "ticket": "1", "cause": "flaky-ci", "at": 100},
            {"id": "b5", "kind": "attempt", "repo": "acme/app", "ticket": "2", "job": "bj4", "head": HEAD_A, "status": "failed", "cause": "missing-proof", "at": 400},
        ],
        "treatment": treatment,
    }


def _shadow_fixture(spec_dict: dict, *, unexpected_delivery: bool = False) -> list[dict]:
    spec = parse_experiment_spec(spec_dict)
    digest = spec.spec_digest()
    return [
        {
            "schema_version": 1,
            "experiment_id": spec.experiment_id,
            "spec_sha256": digest,
            "sample_id": "s-1",
            "allocation_key": "parent:acme/app:10",
            "source": "recorded",
            "baseline_artifact": spec.baseline.to_dict(),
            "treatment_artifact": spec.treatment.to_dict(),
            "baseline": {"prompt_bytes": 1200, "estimated_tokens": 300, "cost_usd": 0.0, "obligations_missing": []},
            "treatment": {"prompt_bytes": 1000, "estimated_tokens": 250, "cost_usd": 0.02, "obligations_missing": []},
            "comparison": {"prompt_bytes_delta": -200, "estimated_tokens_delta": -50, "new_obligations_missing": []},
            "truncated": False,
            "produced_delivery": unexpected_delivery,
            "interpretation": "opt-in shadow comparison off the dispatch path; never affects worker selection or delivery",
        },
        {
            "schema_version": 1,
            "experiment_id": "other-exp",
            "spec_sha256": "0" * 64,
            "sample_id": "s-wrong",
            "allocation_key": "parent:acme/app:99",
            "source": "recorded",
            "baseline_artifact": spec.baseline.to_dict(),
            "treatment_artifact": spec.treatment.to_dict(),
            "baseline": {"prompt_bytes": 1000, "estimated_tokens": 250, "cost_usd": 0.0, "obligations_missing": []},
            "treatment": {"prompt_bytes": 500, "estimated_tokens": 125, "cost_usd": 0.01, "obligations_missing": []},
            "comparison": {"prompt_bytes_delta": -500, "estimated_tokens_delta": -125, "new_obligations_missing": []},
            "truncated": False,
            "produced_delivery": False,
        },
    ]


def _write_inputs(
    directory: Path,
    *,
    spec_data: dict | None = None,
    pairs: list[dict] | None = None,
    attribution: dict | None = None,
    recovery: dict | None = None,
    shadow: list[dict] | None = None,
) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    spec_path = directory / "spec.yml"
    spec_path.write_text(yaml.safe_dump(spec_data or _spec_dict(), sort_keys=False), encoding="utf-8")
    paths["spec"] = spec_path
    if pairs is not None:
        p = directory / "pairs.jsonl"
        p.write_text("\n".join(json.dumps(row) for row in pairs) + "\n", encoding="utf-8")
        paths["pairs"] = p
    if attribution is not None:
        p = directory / "attribution.json"
        p.write_text(json.dumps(attribution, indent=2), encoding="utf-8")
        paths["attribution"] = p
    if recovery is not None:
        p = directory / "recovery.json"
        p.write_text(json.dumps(recovery, indent=2), encoding="utf-8")
        paths["recovery"] = p
    if shadow is not None:
        p = directory / "shadow.jsonl"
        p.write_text("\n".join(json.dumps(row) for row in shadow) + "\n", encoding="utf-8")
        paths["shadow"] = p
    return paths


def _make_snapshot_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE ticket_transitions (
                id INTEGER PRIMARY KEY,
                repo TEXT,
                ticket_id TEXT,
                from_state TEXT,
                to_state TEXT,
                source TEXT,
                at REAL
            );
            INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, source, at)
            VALUES ('acme/app', '1', 'queued', 'shipped', 'poller', 1796904000.0);
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_offline_report_compares_outcomes_attribution_recovery_and_guardrails(tmp_path: Path):
    spec_data = _spec_dict(mode="off")
    secret_trace = "private browser trace /tmp/secret-screenshot.png"
    paths = _write_inputs(
        tmp_path,
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(include_trace=secret_trace),
        recovery=_recovery_fixture(),
        shadow=_shadow_fixture(spec_data),
    )
    spec_before = paths["spec"].read_text(encoding="utf-8")

    result = _run_orch(
        [
            "experiments",
            "report",
            "--spec",
            str(paths["spec"]),
            "--pairs",
            str(paths["pairs"]),
            "--attribution",
            str(paths["attribution"]),
            "--recovery",
            str(paths["recovery"]),
            "--shadow",
            str(paths["shadow"]),
            "--release",
            "R5-2026.12.14",
            "--json",
        ]
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert secret_trace not in result.stdout

    assert report["release"] == "R5-2026.12.14"
    assert report["experiment_id"] == "exp-release-r5"
    assert report["mode"] == "off"
    assert report["experiment_enabled"] is False
    assert report["routing_altered"] is False
    assert report["promoted"] is False
    assert report["candidate_revision"] == spec_data["treatment"]
    assert report["baseline_revision"] == spec_data["baseline"]
    assert report["rollback"] == spec_data["rollback"]
    assert report["verdict"] == "retain"
    assert report["reasons"] == []

    primary = report["matched_outcomes"]["primary_outcome"]
    assert primary["sample_size"]["pairs"] == 10
    assert primary["effect"] == pytest.approx(0.6)
    assert len(primary["ci"]) == 2 and primary["ci"][0] > 0

    attr = report["attribution"]
    assert attr["baseline"]["false_passes"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert attr["treatment"]["false_passes"] == {"numerator": 0, "denominator": 2, "rate": 0.0}
    assert attr["comparison"]["false_pass_rate_delta"] == pytest.approx(-0.5)
    assert attr["baseline"]["unlabelled_runs"] == {"numerator": 1, "denominator": 4}

    rec = report["recovery"]
    assert rec["baseline"]["total"]["unchanged_attempts"] == 2
    assert rec["treatment"]["total"]["unchanged_attempts"] == 1
    assert rec["baseline"]["total"]["recovery_seconds"] == 300
    assert rec["treatment"]["total"]["recovery_seconds"] == 120
    assert rec["delta"]["recovery_seconds"] == -180
    assert rec["delta"]["human_decisions"] == -1

    assert report["shadow"]["matched"] == 1
    assert report["shadow"]["excluded_count"] == 1
    assert report["shadow"]["prompt_bytes_delta"]["mean"] == -200
    assert report["shadow"]["produced_delivery_count"] == 0

    assert report["measured"]["matched_outcomes"]["measured"] is True
    assert report["measured"]["attribution"]["measured"] is True
    assert report["measured"]["recovery"]["measured"] is True
    assert report["measured"]["shadow"]["measured"] is True
    assert report["uncertainty"]["missing_evidence"] == []
    assert report["uncertainty"]["attribution_unlabelled"]["baseline"]["runs"] == "1/4"
    assert report["uncertainty"]["recovery_in_flight"]["baseline"]["unrecovered"] == 1
    assert any("unlabelled" in item for item in report["uncertainty"]["items"])
    assert any("unrecovered" in item for item in report["uncertainty"]["items"])

    assert paths["spec"].read_text(encoding="utf-8") == spec_before


def test_same_inputs_yield_identical_text_and_json_reports_across_order_and_paths(tmp_path: Path):
    spec_data = _spec_dict(mode="off")
    dir_a = tmp_path / "run_a"
    dir_b = tmp_path / "run_b"
    dir_a.mkdir()
    dir_b.mkdir()

    pairs = _pairs_fixture()
    attr = _attribution_fixture()
    rec = _recovery_fixture()
    shadow = _shadow_fixture(spec_data)

    paths_a = _write_inputs(dir_a, spec_data=spec_data, pairs=pairs, attribution=attr, recovery=rec, shadow=shadow)

    attr_rev = copy.deepcopy(attr)
    attr_rev["baseline"]["runs"].reverse()
    attr_rev["baseline"]["rulings"].reverse()
    attr_rev["treatment"]["runs"].reverse()
    rec_rev = {"baseline": list(reversed(rec["baseline"])), "treatment": list(reversed(rec["treatment"]))}
    paths_b = _write_inputs(
        dir_b,
        spec_data=spec_data,
        pairs=list(reversed(pairs)),
        attribution=attr_rev,
        recovery=rec_rev,
        shadow=list(reversed(shadow)),
    )

    for fmt in ([], ["--json"]):
        args_a = [
            "experiments", "report", "--spec", str(paths_a["spec"]),
            "--pairs", str(paths_a["pairs"]), "--attribution", str(paths_a["attribution"]),
            "--recovery", str(paths_a["recovery"]), "--shadow", str(paths_a["shadow"]),
            "--release", "R5", *fmt,
        ]
        args_b = [
            "experiments", "report", "--spec", str(paths_b["spec"]),
            "--pairs", str(paths_b["pairs"]), "--attribution", str(paths_b["attribution"]),
            "--recovery", str(paths_b["recovery"]), "--shadow", str(paths_b["shadow"]),
            "--release", "R5", *fmt,
        ]
        res_a = _run_orch(args_a)
        res_b = _run_orch(args_b)
        assert res_a.returncode == 0 and res_b.returncode == 0
        assert res_a.stdout == res_b.stdout
        assert str(dir_a) not in res_a.stdout
        assert str(dir_b) not in res_b.stdout


def test_missing_evidence_cannot_produce_a_win(tmp_path: Path):
    spec_data = _spec_dict(mode="off")
    paths = _write_inputs(
        tmp_path,
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
        shadow=_shadow_fixture(spec_data),
    )

    no_attr = _run_orch(
        ["experiments", "report", "--spec", str(paths["spec"]), "--pairs", str(paths["pairs"]), "--recovery", str(paths["recovery"]), "--json"]
    )
    assert no_attr.returncode == 0
    rep = json.loads(no_attr.stdout)
    assert rep["verdict"] == "inconclusive"
    assert "attribution" in rep["uncertainty"]["missing_evidence"]

    no_rec = _run_orch(
        ["experiments", "report", "--spec", str(paths["spec"]), "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]), "--json"]
    )
    assert no_rec.returncode == 0
    rep = json.loads(no_rec.stdout)
    assert rep["verdict"] == "inconclusive"
    assert "recovery" in rep["uncertainty"]["missing_evidence"]

    shadow_only = _run_orch(
        ["experiments", "report", "--spec", str(paths["spec"]), "--shadow", str(paths["shadow"]), "--json"]
    )
    assert shadow_only.returncode == 0
    rep = json.loads(shadow_only.stdout)
    assert rep["verdict"] == "inconclusive"
    assert set(rep["uncertainty"]["missing_evidence"]) >= {"matched_outcomes", "attribution", "recovery"}

    unruled = _attribution_fixture()
    unruled["treatment"]["rulings"] = []
    unruled_path = tmp_path / "unruled_attr.json"
    unruled_path.write_text(json.dumps(unruled), encoding="utf-8")
    res_unruled = _run_orch(
        [
            "experiments", "report", "--spec", str(paths["spec"]),
            "--pairs", str(paths["pairs"]), "--attribution", str(unruled_path),
            "--recovery", str(paths["recovery"]), "--json",
        ]
    )
    assert res_unruled.returncode == 0
    rep = json.loads(res_unruled.stdout)
    assert rep["verdict"] == "inconclusive"
    assert "attribution:treatment-unruled" in rep["uncertainty"]["missing_evidence"]


def test_attribution_or_recovery_guardrail_breach_recommends_rollback(tmp_path: Path):
    spec_data = _spec_dict(
        mode="off",
        extra_safety=[
            {"metric": "qa_false_pass_rate", "comparator": "max", "threshold": 0.1, "required": True},
            {"metric": "human_decisions", "comparator": "max_increase", "threshold": 0.0, "required": True},
        ],
    )
    paths = _write_inputs(
        tmp_path,
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(treatment_false_pass=True),
        recovery=_recovery_fixture(treatment_human_decisions=3),
    )

    res = _run_orch(
        [
            "experiments", "report", "--spec", str(paths["spec"]),
            "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]),
            "--recovery", str(paths["recovery"]), "--json",
        ]
    )
    assert res.returncode == 0, res.stderr
    rep = json.loads(res.stdout)
    assert rep["verdict"] == "rollback"
    assert rep["promoted"] is False
    assert rep["routing_altered"] is False
    assert rep["rollback"]["target"] == spec_data["rollback"]["target"]
    by_metric = {g["metric"]: g for g in rep["guardrails"]}
    assert by_metric["qa_false_pass_rate"]["status"] == "fail"
    assert by_metric["qa_false_pass_rate"]["source"] == "attribution"
    assert by_metric["human_decisions"]["status"] == "fail"
    assert by_metric["human_decisions"]["source"] == "recovery"


def test_snapshot_db_is_read_only_and_deterministic_and_out_file_works(tmp_path: Path):
    spec_data = _spec_dict(mode="off")
    paths = _write_inputs(
        tmp_path,
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    db_path = _make_snapshot_db(tmp_path / "orch.db")
    db_bytes_before = db_path.read_bytes()
    out_file = tmp_path / "release-report.txt"

    args = [
        "experiments", "report", "--spec", str(paths["spec"]),
        "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]),
        "--recovery", str(paths["recovery"]), "--db", str(db_path),
        "--release", "R5",
    ]
    run1 = _run_orch([*args, "--out", str(out_file)])
    assert run1.returncode == 0, run1.stderr
    assert run1.stdout == ""
    text1 = out_file.read_text(encoding="utf-8")

    run2 = _run_orch(args)
    assert run2.returncode == 0, run2.stderr
    assert run2.stdout == text1

    assert "candidate revision: builder-prompt@2.0.0" in text1
    assert "rollback target: builder-prompt@1.0.0" in text1
    assert "routing altered: false" in text1
    assert "verdict: retain" in text1
    assert "snapshot_db" in text1
    assert db_path.read_bytes() == db_bytes_before


def test_usage_and_error_handling_and_cli_help(tmp_path: Path):
    assert "  experiments      " in cli.USAGE

    spec_path = tmp_path / "spec.yml"
    spec_path.write_text(yaml.safe_dump(_spec_dict(), sort_keys=False), encoding="utf-8")

    bad_since = _run_orch(["experiments", "report", "--spec", str(spec_path), "--since", "2026-12-01T00:00:00Z"])
    assert bad_since.returncode == 2

    overwrite = _run_orch(["experiments", "report", "--spec", str(spec_path), "--out", str(spec_path)])
    assert overwrite.returncode == 1
    assert "same file" in overwrite.stderr

    bad_pairs = tmp_path / "bad.jsonl"
    bad_pairs.write_text("{not json\n", encoding="utf-8")
    res_bad = _run_orch(["experiments", "report", "--spec", str(spec_path), "--pairs", str(bad_pairs)])
    assert res_bad.returncode == 1
    assert "bad.jsonl" in res_bad.stderr


def test_stop_conditions_and_shadow_unexpected_delivery_block_win_or_rollback(tmp_path: Path):
    pause_spec = _spec_dict(
        mode="off",
        stop_conditions=[
            {
                "name": "pause-on-recovery-time",
                "metric": "recovery_seconds",
                "comparator": "ge",
                "threshold": 100.0,
                "action": "pause",
            }
        ],
    )
    paths = _write_inputs(
        tmp_path / "pause",
        spec_data=pause_spec,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    res_pause = _run_orch(
        [
            "experiments", "report", "--spec", str(paths["spec"]),
            "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]),
            "--recovery", str(paths["recovery"]), "--json",
        ]
    )
    assert res_pause.returncode == 0, res_pause.stderr
    rep_pause = json.loads(res_pause.stdout)
    assert rep_pause["verdict"] == "inconclusive"
    assert "stop-condition:pause-on-recovery-time:pause" in rep_pause["reasons"]

    missing_stop_spec = _spec_dict(
        mode="off",
        stop_conditions=[
            {
                "name": "missing-metric-guard",
                "metric": "unobserved_latency_ms",
                "comparator": "gt",
                "threshold": 500.0,
                "action": "rollback",
            }
        ],
    )
    paths_missing = _write_inputs(
        tmp_path / "missing_stop",
        spec_data=missing_stop_spec,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    res_missing = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_missing["spec"]),
            "--pairs", str(paths_missing["pairs"]), "--attribution", str(paths_missing["attribution"]),
            "--recovery", str(paths_missing["recovery"]), "--json",
        ]
    )
    assert res_missing.returncode == 0, res_missing.stderr
    rep_missing = json.loads(res_missing.stdout)
    assert rep_missing["verdict"] == "inconclusive"
    assert "stop-condition-insufficient:missing-metric-guard" in rep_missing["reasons"]

    spec_data = _spec_dict(mode="shadow")
    paths_shadow = _write_inputs(
        tmp_path / "bad_shadow",
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
        shadow=_shadow_fixture(spec_data, unexpected_delivery=True),
    )
    res_shadow = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_shadow["spec"]),
            "--pairs", str(paths_shadow["pairs"]), "--attribution", str(paths_shadow["attribution"]),
            "--recovery", str(paths_shadow["recovery"]), "--shadow", str(paths_shadow["shadow"]), "--json",
        ]
    )
    assert res_shadow.returncode == 0, res_shadow.stderr
    rep_shadow = json.loads(res_shadow.stdout)
    assert rep_shadow["verdict"] == "rollback"
    assert "shadow-unexpected-delivery" in rep_shadow["reasons"]
    assert rep_shadow["shadow"]["produced_delivery_count"] == 1


def test_moved_head_links_and_audit_gaps_and_shared_rulings(tmp_path: Path):
    spec_data = _spec_dict(mode="off")
    attr = _attribution_fixture()
    moved_run = {
        "identity": {
            "repo": "acme/app",
            "run_id": "t-moved",
            "head": HEAD_B,
            "base_commit": BASE_SHA,
            "current_head": MOVED_SHA,
        },
        "runner": "codex",
        "result": "PASS",
        "scenarios": {"checkout": "verified"},
        "audit": [{"kind": "head-moved", "scenario": None, "lane": None, "detail": "head moved"}],
    }
    shared_rulings = [*attr["baseline"]["rulings"], *attr["treatment"]["rulings"]]
    shared_attr = {
        "baseline": {"runs": attr["baseline"]["runs"]},
        "treatment": {"runs": [*attr["treatment"]["runs"], moved_run]},
        "rulings": shared_rulings,
    }
    pairs_json = tmp_path / "pairs.json"
    pairs_json.write_text(json.dumps({"pairs": _pairs_fixture()}), encoding="utf-8")
    rec_wrapped = tmp_path / "recovery.json"
    rec = _recovery_fixture()
    rec_wrapped.write_text(
        json.dumps({"baseline": {"events": rec["baseline"]}, "treatment": {"events": rec["treatment"]}}),
        encoding="utf-8",
    )
    spec_path = tmp_path / "spec.yml"
    spec_path.write_text(yaml.safe_dump(spec_data, sort_keys=False), encoding="utf-8")
    attr_path = tmp_path / "attr.json"
    attr_path.write_text(json.dumps(shared_attr), encoding="utf-8")

    res = _run_orch(
        [
            "experiments", "report", "--spec", str(spec_path),
            "--pairs", str(pairs_json), "--attribution", str(attr_path),
            "--recovery", str(rec_wrapped), "--json",
        ]
    )
    assert res.returncode == 0, res.stderr
    rep = json.loads(res.stdout)
    assert rep["verdict"] == "retain"
    assert rep["attribution"]["treatment"]["links"] == [
        {"project": "acme/app", "run_id": "t-moved", "head": HEAD_B, "copies": 1, "moved_to": [MOVED_SHA]}
    ]
    assert rep["uncertainty"]["attribution_moved_or_replayed_links"]["treatment"] == 1
    assert any("moved-head" in item for item in rep["uncertainty"]["items"])


def test_single_line_jsonl_pairs_and_shadow_files_load_cleanly(tmp_path: Path):
    spec_data = _spec_dict(mode="shadow", min_units=1)
    paths = _write_inputs(
        tmp_path,
        spec_data=spec_data,
        pairs=_pairs_fixture()[:1],
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
        shadow=_shadow_fixture(spec_data)[:1],
    )
    res = _run_orch(
        [
            "experiments", "report", "--spec", str(paths["spec"]),
            "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]),
            "--recovery", str(paths["recovery"]), "--shadow", str(paths["shadow"]), "--json",
        ]
    )
    assert res.returncode == 0, res.stderr
    rep = json.loads(res.stdout)
    assert rep["matched_outcomes"]["sample_sizes"]["submitted"] == 1
    assert rep["shadow"]["matched"] == 1
    assert rep["verdict"] == "inconclusive"
    assert "no-uncertainty-estimate" in rep["reasons"]


