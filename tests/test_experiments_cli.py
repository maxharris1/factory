from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lib import cli, experiment_score, job_detail
from lib.commands import experiments as experiments_cmd
from lib.experiment_spec import parse_experiment_spec
from tests.test_eval_metrics import _raw_job, setup as setup_metrics_db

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
    assert report["measured"]["matched_outcomes"]["joint_pairs"] == 10
    assert report["measured"]["matched_outcomes"]["joint_missing"] == {
        "escaped_defect_rate": 0, "missing_mandatory_proof_count": 0,
    }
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


def test_attribution_requires_usable_audited_comparisons_and_preserves_absent_audits(tmp_path: Path):
    spec_data = _spec_dict(mode="off")

    empty_treat = _attribution_fixture()
    for run in empty_treat["treatment"]["runs"]:
        run["result"] = None
        run["scenarios"] = {}
    paths_empty = _write_inputs(
        tmp_path / "empty_treat",
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=empty_treat,
        recovery=_recovery_fixture(),
    )
    res_empty = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_empty["spec"]),
            "--pairs", str(paths_empty["pairs"]), "--attribution", str(paths_empty["attribution"]),
            "--recovery", str(paths_empty["recovery"]), "--json",
        ]
    )
    assert res_empty.returncode == 0, res_empty.stderr
    rep_empty = json.loads(res_empty.stdout)
    assert rep_empty["verdict"] == "inconclusive"
    assert rep_empty["measured"]["attribution"]["measured"] is False
    assert rep_empty["attribution"]["treatment"]["measured"] is False
    assert rep_empty["attribution"]["treatment"]["audited_comparisons"] == 0
    assert "attribution:treatment-no-audited-comparisons" in rep_empty["uncertainty"]["missing_evidence"]

    partial_treat = _attribution_fixture()
    for run in partial_treat["treatment"]["runs"]:
        run["result"] = "PARTIAL"
        run["scenarios"] = {"checkout": {"cause": "unknown", "role": "qa", "observation": "partial"}}
    paths_partial = _write_inputs(
        tmp_path / "partial_treat",
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=partial_treat,
        recovery=_recovery_fixture(),
    )
    res_partial = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_partial["spec"]),
            "--pairs", str(paths_partial["pairs"]), "--attribution", str(paths_partial["attribution"]),
            "--recovery", str(paths_partial["recovery"]), "--json",
        ]
    )
    assert res_partial.returncode == 0, res_partial.stderr
    rep_partial = json.loads(res_partial.stdout)
    assert rep_partial["verdict"] == "inconclusive"
    assert rep_partial["measured"]["attribution"]["measured"] is False
    assert "attribution:treatment-no-audited-comparisons" in rep_partial["uncertainty"]["missing_evidence"]

    fp_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "qa_false_pass_rate", "comparator": "max", "threshold": 0.0, "required": True}],
    )
    for label, audit_mode in (("omitted", "omit"), ("null", None), ("unknown", "unknown")):
        attr_absent = _attribution_fixture()
        for run in attr_absent["treatment"]["runs"]:
            if audit_mode == "omit":
                del run["audit"]
            else:
                run["audit"] = audit_mode
        paths_absent = _write_inputs(
            tmp_path / f"audit_{label}",
            spec_data=fp_spec,
            pairs=_pairs_fixture(),
            attribution=attr_absent,
            recovery=_recovery_fixture(),
        )
        res_absent = _run_orch(
            [
                "experiments", "report", "--spec", str(paths_absent["spec"]),
                "--pairs", str(paths_absent["pairs"]), "--attribution", str(paths_absent["attribution"]),
                "--recovery", str(paths_absent["recovery"]), "--json",
            ]
        )
        assert res_absent.returncode == 0, res_absent.stderr
        rep_absent = json.loads(res_absent.stdout)
        assert rep_absent["verdict"] == "inconclusive"
        assert rep_absent["measured"]["attribution"]["measured"] is False
        assert rep_absent["attribution"]["treatment"]["false_passes"] == {"numerator": 0, "denominator": 0, "rate": None}
        assert rep_absent["attribution"]["treatment"]["false_failures"] == {"numerator": 0, "denominator": 0, "rate": None}
        assert rep_absent["attribution"]["treatment"]["unknown_audit_runs"] == 3
        assert all(row["qa"] == "unknown" for row in rep_absent["attribution"]["treatment"]["confusion"])
        by_metric = {g["metric"]: g for g in rep_absent["guardrails"]}
        assert by_metric["qa_false_pass_rate"]["status"] == "insufficient"
        assert rep_absent["uncertainty"]["attribution_unknown_audit_runs"]["treatment"] == 3
        assert any("unknown audit" in item for item in rep_absent["uncertainty"]["items"])

    mixed_attr = _attribution_fixture()
    del mixed_attr["treatment"]["runs"][0]["audit"]
    paths_mixed = _write_inputs(
        tmp_path / "audit_mixed",
        spec_data=fp_spec,
        pairs=_pairs_fixture(),
        attribution=mixed_attr,
        recovery=_recovery_fixture(),
    )
    res_mixed = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_mixed["spec"]),
            "--pairs", str(paths_mixed["pairs"]), "--attribution", str(paths_mixed["attribution"]),
            "--recovery", str(paths_mixed["recovery"]), "--json",
        ]
    )
    assert res_mixed.returncode == 0, res_mixed.stderr
    rep_mixed = json.loads(res_mixed.stdout)
    assert rep_mixed["attribution"]["treatment"]["false_passes"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
    assert rep_mixed["attribution"]["treatment"]["unknown_audit_runs"] == 1
    assert {"operator": "verified", "qa": "unknown", "count": 1} in rep_mixed["attribution"]["treatment"]["confusion"]
    assert rep_mixed["uncertainty"]["attribution_unknown_audit_runs"]["treatment"] == 1
    assert "attribution:treatment-unknown-audit" in rep_mixed["uncertainty"]["missing_evidence"]
    assert rep_mixed["verdict"] == "inconclusive"


def test_matched_outcomes_distinguishes_eligible_pairs_from_measured_values(tmp_path: Path):
    spec_data = _spec_dict(mode="off")

    empty_outcomes = _pairs_fixture()
    for pair in empty_outcomes:
        pair["baseline"]["outcomes"] = {}
        pair["treatment"]["outcomes"] = {}
    paths_empty = _write_inputs(
        tmp_path / "empty_outcomes",
        spec_data=spec_data,
        pairs=empty_outcomes,
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    res_empty = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_empty["spec"]),
            "--pairs", str(paths_empty["pairs"]), "--attribution", str(paths_empty["attribution"]),
            "--recovery", str(paths_empty["recovery"]), "--json",
        ]
    )
    assert res_empty.returncode == 0, res_empty.stderr
    rep_empty = json.loads(res_empty.stdout)
    mo = rep_empty["measured"]["matched_outcomes"]
    assert mo["provided"] is True
    assert mo["measured"] is False
    assert mo["eligible_pairs"] == 10
    assert mo["scored_pairs"] == 0
    assert mo["measured_primary_pairs"] == 0
    assert mo["observed_guardrails"] == {}
    assert "matched_outcomes:primary" in rep_empty["uncertainty"]["missing_evidence"]
    assert rep_empty["verdict"] == "inconclusive"

    guard_only = _pairs_fixture()
    for pair in guard_only:
        del pair["baseline"]["outcomes"]["first_review_approval_rate"]
        del pair["treatment"]["outcomes"]["first_review_approval_rate"]
    paths_guard = _write_inputs(
        tmp_path / "guard_only",
        spec_data=spec_data,
        pairs=guard_only,
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    res_guard = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_guard["spec"]),
            "--pairs", str(paths_guard["pairs"]), "--attribution", str(paths_guard["attribution"]),
            "--recovery", str(paths_guard["recovery"]), "--json",
        ]
    )
    assert res_guard.returncode == 0, res_guard.stderr
    rep_guard = json.loads(res_guard.stdout)
    mo_guard = rep_guard["measured"]["matched_outcomes"]
    assert mo_guard["measured"] is False
    assert mo_guard["eligible_pairs"] == 10
    assert mo_guard["measured_primary_pairs"] == 0
    assert mo_guard["observed_guardrails"] == {"escaped_defect_rate": 10, "missing_mandatory_proof_count": 10}
    assert "matched_outcomes:primary" in rep_guard["uncertainty"]["missing_evidence"]

    excluded_pairs = _pairs_fixture()
    for pair in excluded_pairs:
        pair["treatment"]["project"] = "other/repo"
    paths_excl = _write_inputs(
        tmp_path / "excluded",
        spec_data=spec_data,
        pairs=excluded_pairs,
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    res_excl = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_excl["spec"]),
            "--pairs", str(paths_excl["pairs"]), "--attribution", str(paths_excl["attribution"]),
            "--recovery", str(paths_excl["recovery"]), "--json",
        ]
    )
    assert res_excl.returncode == 0, res_excl.stderr
    rep_excl = json.loads(res_excl.stdout)
    assert rep_excl["measured"]["matched_outcomes"]["measured"] is False
    assert rep_excl["measured"]["matched_outcomes"]["eligible_pairs"] == 0
    assert rep_excl["measured"]["matched_outcomes"]["scored_pairs"] == 0
    assert "matched_outcomes:no-eligible-pairs" in rep_excl["uncertainty"]["missing_evidence"]


def test_overlapping_guardrail_and_stop_condition_sources_do_not_mask_breaches_or_conflicts(tmp_path: Path):
    rec_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "human_decisions", "comparator": "max_increase", "threshold": 0.0, "required": True}],
    )
    pairs_hd0 = _pairs_fixture()
    for pair in pairs_hd0:
        pair["baseline"]["outcomes"]["human_decisions"] = 0
        pair["treatment"]["outcomes"]["human_decisions"] = 0

    paths_breach = _write_inputs(
        tmp_path / "rec_breach_overlap",
        spec_data=rec_spec,
        pairs=pairs_hd0,
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(treatment_human_decisions=3),
    )
    res_breach = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_breach["spec"]),
            "--pairs", str(paths_breach["pairs"]), "--attribution", str(paths_breach["attribution"]),
            "--recovery", str(paths_breach["recovery"]), "--json",
        ]
    )
    assert res_breach.returncode == 0, res_breach.stderr
    rep_breach = json.loads(res_breach.stdout)
    assert rep_breach["verdict"] == "rollback"
    by_metric = {g["metric"]: g for g in rep_breach["guardrails"]}
    assert by_metric["human_decisions"]["status"] == "fail"
    assert by_metric["human_decisions"]["source"] == "recovery"
    assert by_metric["human_decisions"]["observed"] == pytest.approx(2.0)
    assert by_metric["human_decisions"]["conflict"] is True
    assert "human_decisions" in rep_breach["uncertainty"]["guardrail_source_conflicts"]

    paths_pass_conflict = _write_inputs(
        tmp_path / "rec_pass_conflict",
        spec_data=rec_spec,
        pairs=pairs_hd0,
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(treatment_human_decisions=0),
    )
    res_pass_conflict = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_pass_conflict["spec"]),
            "--pairs", str(paths_pass_conflict["pairs"]), "--attribution", str(paths_pass_conflict["attribution"]),
            "--recovery", str(paths_pass_conflict["recovery"]), "--json",
        ]
    )
    assert res_pass_conflict.returncode == 0, res_pass_conflict.stderr
    rep_pass_conflict = json.loads(res_pass_conflict.stdout)
    assert rep_pass_conflict["verdict"] == "inconclusive"
    assert "guardrail-source-conflict:human_decisions" in rep_pass_conflict["reasons"]
    assert "human_decisions" in rep_pass_conflict["uncertainty"]["guardrail_source_conflicts"]

    attr_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "qa_false_pass_rate", "comparator": "max", "threshold": 0.1, "required": True}],
    )
    pairs_fp0 = _pairs_fixture()
    for pair in pairs_fp0:
        pair["baseline"]["outcomes"]["qa_false_pass_rate"] = 0.0
        pair["treatment"]["outcomes"]["qa_false_pass_rate"] = 0.0
    paths_attr = _write_inputs(
        tmp_path / "attr_breach_overlap",
        spec_data=attr_spec,
        pairs=pairs_fp0,
        attribution=_attribution_fixture(treatment_false_pass=True),
        recovery=_recovery_fixture(),
    )
    res_attr = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_attr["spec"]),
            "--pairs", str(paths_attr["pairs"]), "--attribution", str(paths_attr["attribution"]),
            "--recovery", str(paths_attr["recovery"]), "--json",
        ]
    )
    assert res_attr.returncode == 0, res_attr.stderr
    rep_attr = json.loads(res_attr.stdout)
    assert rep_attr["verdict"] == "rollback"
    by_metric = {g["metric"]: g for g in rep_attr["guardrails"]}
    assert by_metric["qa_false_pass_rate"]["status"] == "fail"
    assert by_metric["qa_false_pass_rate"]["source"] == "attribution"
    assert by_metric["qa_false_pass_rate"]["conflict"] is True

    stop_spec = _spec_dict(
        mode="off",
        stop_conditions=[
            {
                "name": "rollback-on-recovery-seconds",
                "metric": "recovery_seconds",
                "comparator": "ge",
                "threshold": 100.0,
                "action": "rollback",
            }
        ],
    )
    pairs_rs0 = _pairs_fixture()
    for pair in pairs_rs0:
        pair["baseline"]["outcomes"]["recovery_seconds"] = 0.0
        pair["treatment"]["outcomes"]["recovery_seconds"] = 0.0
    paths_stop = _write_inputs(
        tmp_path / "stop_overlap",
        spec_data=stop_spec,
        pairs=pairs_rs0,
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )
    res_stop = _run_orch(
        [
            "experiments", "report", "--spec", str(paths_stop["spec"]),
            "--pairs", str(paths_stop["pairs"]), "--attribution", str(paths_stop["attribution"]),
            "--recovery", str(paths_stop["recovery"]), "--json",
        ]
    )
    assert res_stop.returncode == 0, res_stop.stderr
    rep_stop = json.loads(res_stop.stdout)
    assert rep_stop["verdict"] == "rollback"
    assert "stop-condition:rollback-on-recovery-seconds" in rep_stop["reasons"]
    assert rep_stop["stop_conditions"][0]["source"] == "recovery"
    assert rep_stop["stop_conditions"][0]["conflict"] is True


def test_snapshot_db_fingerprint_accounts_for_referenced_sidecars_and_reports_missing_ones(tmp_path: Path):
    spec_data = _spec_dict(mode="off")
    paths = _write_inputs(
        tmp_path / "inputs",
        spec_data=spec_data,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(),
        recovery=_recovery_fixture(),
    )

    orig_dir = tmp_path / "orig"
    _dispatcher, queue = setup_metrics_db(orig_dir)
    with sqlite3.connect(queue.path) as conn:
        _raw_job(conn, "20", "fix", {"instruction": "CI failed on h1"}, head="h1")
        conn.commit()
    with queue.connect() as conn:
        assert job_detail.spill_existing(conn) == 1
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    full_copy_dir = tmp_path / "full_copy"
    full_copy_dir.mkdir()
    full_copy_db = full_copy_dir / "orch.db"
    shutil.copy2(queue.path, full_copy_db)
    shutil.copytree(orig_dir / job_detail.DIRECTORY, full_copy_dir / job_detail.DIRECTORY)

    no_sidecar_dir = tmp_path / "no_sidecar"
    no_sidecar_dir.mkdir()
    no_sidecar_db = no_sidecar_dir / "orch.db"
    shutil.copy2(queue.path, no_sidecar_db)
    assert queue.path.read_bytes() == no_sidecar_db.read_bytes()

    modified_sidecar_dir = tmp_path / "modified_sidecar"
    modified_sidecar_dir.mkdir()
    modified_sidecar_db = modified_sidecar_dir / "orch.db"
    shutil.copy2(queue.path, modified_sidecar_db)
    shutil.copytree(orig_dir / job_detail.DIRECTORY, modified_sidecar_dir / job_detail.DIRECTORY)
    sidecar_files = list((modified_sidecar_dir / job_detail.DIRECTORY).glob("*.json"))
    assert len(sidecar_files) == 1
    sidecar_files[0].write_text(json.dumps({"instruction": "address the review"}), encoding="utf-8")

    incomplete_sidecar_dir = tmp_path / "incomplete_sidecar"
    incomplete_sidecar_dir.mkdir()
    incomplete_sidecar_db = incomplete_sidecar_dir / "orch.db"
    shutil.copy2(queue.path, incomplete_sidecar_db)
    shutil.copytree(orig_dir / job_detail.DIRECTORY, incomplete_sidecar_dir / job_detail.DIRECTORY)
    inc_files = list((incomplete_sidecar_dir / job_detail.DIRECTORY).glob("*.json"))
    inc_files[0].write_text(json.dumps({}), encoding="utf-8")

    def _run_with_db(db: Path) -> tuple[str, dict]:
        res = _run_orch(
            [
                "experiments", "report", "--spec", str(paths["spec"]),
                "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]),
                "--recovery", str(paths["recovery"]), "--db", str(db), "--json",
            ]
        )
        assert res.returncode == 0, res.stderr
        return res.stdout, json.loads(res.stdout)

    out_orig, rep_orig = _run_with_db(queue.path)
    out_full, rep_full = _run_with_db(full_copy_db)
    _out_no, rep_no = _run_with_db(no_sidecar_db)
    _out_mod, rep_mod = _run_with_db(modified_sidecar_db)
    _out_inc, rep_inc = _run_with_db(incomplete_sidecar_db)

    assert out_orig == out_full
    assert rep_orig["snapshot"]["metrics"]["ci-fix-without-log"] == 1
    assert rep_orig["measured"]["snapshot_db"]["measured"] is True
    assert rep_orig["measured"]["snapshot_db"]["referenced_sidecars"] == 1
    assert rep_orig["measured"]["snapshot_db"]["present_sidecars"] == 1
    assert rep_orig["measured"]["snapshot_db"]["missing_sidecars"] == 0
    assert rep_orig["uncertainty"]["missing_snapshot_sidecars"] == []

    assert rep_no["snapshot"]["metrics"]["ci-fix-without-log"] == 0
    assert rep_no["measured"]["snapshot_db"]["sha256"] != rep_orig["measured"]["snapshot_db"]["sha256"]
    assert rep_no["measured"]["snapshot_db"]["measured"] is False
    assert rep_no["measured"]["snapshot_db"]["missing_sidecars"] == 1
    assert len(rep_no["uncertainty"]["missing_snapshot_sidecars"]) == 1
    assert rep_no["uncertainty"]["missing_snapshot_sidecars"][0]["reason"] == "missing-file"
    assert any("job-detail" in item for item in rep_no["uncertainty"]["items"])

    assert rep_mod["snapshot"]["metrics"]["ci-fix-without-log"] == 0
    assert rep_mod["measured"]["snapshot_db"]["sha256"] != rep_orig["measured"]["snapshot_db"]["sha256"]
    assert rep_mod["measured"]["snapshot_db"]["sha256"] != rep_no["measured"]["snapshot_db"]["sha256"]
    assert rep_mod["measured"]["snapshot_db"]["measured"] is True

    assert rep_inc["measured"]["snapshot_db"]["sha256"] != rep_orig["measured"]["snapshot_db"]["sha256"]
    assert rep_inc["measured"]["snapshot_db"]["measured"] is False
    assert rep_inc["measured"]["snapshot_db"]["missing_sidecars"] == 1
    assert rep_inc["uncertainty"]["missing_snapshot_sidecars"][0]["reason"] == "missing-keys"


def _report_json(directory: Path, *, spec_data: dict, pairs: list[dict], attribution: dict, recovery: dict) -> dict:
    paths = _write_inputs(
        directory,
        spec_data=spec_data,
        pairs=pairs,
        attribution=attribution,
        recovery=recovery,
    )
    res = _run_orch(
        [
            "experiments", "report", "--spec", str(paths["spec"]),
            "--pairs", str(paths["pairs"]), "--attribution", str(paths["attribution"]),
            "--recovery", str(paths["recovery"]), "--json",
        ]
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_unknown_or_unruled_attribution_cannot_turn_guardrail_or_stop_failure_into_retain(tmp_path: Path):
    fp_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "qa_false_pass_rate", "comparator": "max", "threshold": 0.0, "required": True}],
    )

    rep_clean = _report_json(
        tmp_path / "clean_false_pass",
        spec_data=fp_spec,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(treatment_false_pass=True),
        recovery=_recovery_fixture(),
    )
    assert rep_clean["attribution"]["treatment"]["false_passes"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert {g["metric"]: g for g in rep_clean["guardrails"]}["qa_false_pass_rate"]["status"] == "fail"
    assert rep_clean["verdict"] == "rollback"

    for label, audit_mode in (("omitted", "omit"), ("null", None), ("unknown", "unknown")):
        attr = _attribution_fixture(treatment_false_pass=True)
        if audit_mode == "omit":
            del attr["treatment"]["runs"][0]["audit"]
        else:
            attr["treatment"]["runs"][0]["audit"] = audit_mode
        rep = _report_json(
            tmp_path / f"mixed_fp_{label}",
            spec_data=fp_spec,
            pairs=_pairs_fixture(),
            attribution=attr,
            recovery=_recovery_fixture(),
        )
        assert rep["attribution"]["treatment"]["false_passes"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
        assert rep["attribution"]["treatment"]["unknown_audit_runs"] == 1
        guard = {g["metric"]: g for g in rep["guardrails"]}["qa_false_pass_rate"]
        assert guard["observed"] == 0.0
        assert guard["status"] == "insufficient"
        assert "attribution:treatment-unknown-audit" in rep["uncertainty"]["missing_evidence"]
        assert "guardrail-insufficient:qa_false_pass_rate" in rep["reasons"]
        assert rep["verdict"] == "inconclusive"

    confirmed_breach = _attribution_fixture(treatment_false_pass=True)
    del confirmed_breach["treatment"]["runs"][1]["audit"]
    rep_breach = _report_json(
        tmp_path / "confirmed_breach_with_unknown",
        spec_data=fp_spec,
        pairs=_pairs_fixture(),
        attribution=confirmed_breach,
        recovery=_recovery_fixture(),
    )
    assert rep_breach["attribution"]["treatment"]["false_passes"] == {"numerator": 1, "denominator": 1, "rate": 1.0}
    assert {g["metric"]: g for g in rep_breach["guardrails"]}["qa_false_pass_rate"]["status"] == "fail"
    assert rep_breach["verdict"] == "rollback"

    inc_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "qa_false_pass_rate", "comparator": "max_increase", "threshold": 0.0, "required": True}],
    )
    base_attr = _attribution_fixture(treatment_false_pass=True)
    extra_b = copy.deepcopy(base_attr["baseline"]["runs"][0])
    extra_b["identity"]["run_id"] = "b5"
    extra_b_ruling = copy.deepcopy(base_attr["baseline"]["rulings"][0])
    extra_b_ruling["identity"]["run_id"] = "b5"
    base_attr["baseline"]["runs"].append(extra_b)
    base_attr["baseline"]["rulings"].append(extra_b_ruling)
    rep_base_clean = _report_json(
        tmp_path / "baseline_clean",
        spec_data=inc_spec,
        pairs=_pairs_fixture(),
        attribution=base_attr,
        recovery=_recovery_fixture(),
    )
    assert rep_base_clean["verdict"] == "rollback"
    base_missing = copy.deepcopy(base_attr)
    del base_missing["baseline"]["runs"][0]["audit"]
    rep_base_missing = _report_json(
        tmp_path / "baseline_unknown",
        spec_data=inc_spec,
        pairs=_pairs_fixture(),
        attribution=base_missing,
        recovery=_recovery_fixture(),
    )
    assert rep_base_missing["attribution"]["baseline"]["false_passes"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert {g["metric"]: g for g in rep_base_missing["guardrails"]}["qa_false_pass_rate"]["status"] == "insufficient"
    assert "attribution:baseline-unknown-audit" in rep_base_missing["uncertainty"]["missing_evidence"]
    assert rep_base_missing["verdict"] == "inconclusive"

    count_ff_spec = _spec_dict(
        mode="off",
        extra_safety=[
            {"metric": "qa_false_passes", "comparator": "max", "threshold": 0.0, "required": True},
            {"metric": "qa_false_failure_rate", "comparator": "max", "threshold": 0.0, "required": True},
        ],
    )
    ff_attr = _attribution_fixture(treatment_false_pass=True)
    extra_ff = copy.deepcopy(ff_attr["treatment"]["runs"][2])
    extra_ff["identity"]["run_id"] = "t4"
    extra_ff_ruling = copy.deepcopy(ff_attr["treatment"]["rulings"][2])
    extra_ff_ruling["identity"]["run_id"] = "t4"
    extra_ff_ruling["result"] = "PASS"
    extra_ff_ruling["scenarios"] = {"checkout": "verified"}
    del ff_attr["treatment"]["runs"][0]["audit"]
    del extra_ff["audit"]
    ff_attr["treatment"]["runs"].append(extra_ff)
    ff_attr["treatment"]["rulings"].append(extra_ff_ruling)
    rep_count_ff = _report_json(
        tmp_path / "count_and_ff",
        spec_data=count_ff_spec,
        pairs=_pairs_fixture(),
        attribution=ff_attr,
        recovery=_recovery_fixture(),
    )
    by_metric = {g["metric"]: g for g in rep_count_ff["guardrails"]}
    assert by_metric["qa_false_passes"]["status"] == "insufficient"
    assert by_metric["qa_false_failure_rate"]["status"] == "insufficient"
    assert rep_count_ff["verdict"] == "inconclusive"

    stop_spec = _spec_dict(
        mode="off",
        stop_conditions=[
            {
                "name": "rollback-on-false-pass",
                "metric": "qa_false_pass_rate",
                "comparator": "gt",
                "threshold": 0.0,
                "action": "rollback",
            }
        ],
    )
    stop_attr = _attribution_fixture(treatment_false_pass=True)
    del stop_attr["treatment"]["runs"][0]["audit"]
    rep_stop = _report_json(
        tmp_path / "stop_unknown_audit",
        spec_data=stop_spec,
        pairs=_pairs_fixture(),
        attribution=stop_attr,
        recovery=_recovery_fixture(),
    )
    assert rep_stop["stop_conditions"][0]["status"] == "insufficient"
    assert rep_stop["stop_conditions"][0]["triggered"] is False
    assert "stop-condition-insufficient:rollback-on-false-pass" in rep_stop["reasons"]
    assert rep_stop["verdict"] == "inconclusive"

    unruled_fp = _attribution_fixture(treatment_false_pass=True)
    unruled_fp["treatment"]["rulings"] = unruled_fp["treatment"]["rulings"][1:]
    rep_unruled = _report_json(
        tmp_path / "unruled_false_pass",
        spec_data=fp_spec,
        pairs=_pairs_fixture(),
        attribution=unruled_fp,
        recovery=_recovery_fixture(),
    )
    assert rep_unruled["attribution"]["treatment"]["false_passes"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
    assert {g["metric"]: g for g in rep_unruled["guardrails"]}["qa_false_pass_rate"]["status"] == "insufficient"
    assert rep_unruled["verdict"] == "inconclusive"

    pairs_fp0 = _pairs_fixture()
    for pair in pairs_fp0:
        pair["baseline"]["outcomes"]["qa_false_pass_rate"] = 0.0
        pair["treatment"]["outcomes"]["qa_false_pass_rate"] = 0.0
    overlap_attr = _attribution_fixture(treatment_false_pass=True)
    del overlap_attr["treatment"]["runs"][0]["audit"]
    rep_overlap = _report_json(
        tmp_path / "overlap_unknown_audit",
        spec_data=fp_spec,
        pairs=pairs_fp0,
        attribution=overlap_attr,
        recovery=_recovery_fixture(),
    )
    guard_overlap = {g["metric"]: g for g in rep_overlap["guardrails"]}["qa_false_pass_rate"]
    assert guard_overlap["status"] == "insufficient"
    assert guard_overlap["source"] == "attribution"
    assert guard_overlap["conflict"] is True
    assert rep_overlap["verdict"] == "inconclusive"

    zero_pass_attr = _attribution_fixture(treatment_false_pass=True)
    zero_pass_attr["treatment"]["runs"] = [zero_pass_attr["treatment"]["runs"][2]]
    zero_pass_attr["treatment"]["rulings"] = [zero_pass_attr["treatment"]["rulings"][2]]
    rep_zero_pass = _report_json(
        tmp_path / "overlap_zero_audited_passes",
        spec_data=fp_spec,
        pairs=pairs_fp0,
        attribution=zero_pass_attr,
        recovery=_recovery_fixture(),
    )
    guard_zero = {g["metric"]: g for g in rep_zero_pass["guardrails"]}["qa_false_pass_rate"]
    assert guard_zero["status"] == "insufficient"
    assert guard_zero["source"] == "attribution"
    assert guard_zero["conflict"] is True
    assert rep_zero_pass["verdict"] == "inconclusive"


def test_ruled_runs_with_missing_result_or_audit_gap_cannot_produce_a_win(tmp_path: Path):
    fp_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "qa_false_pass_rate", "comparator": "max", "threshold": 0.0, "required": True}],
    )
    stop_spec = _spec_dict(
        mode="off",
        stop_conditions=[
            {
                "name": "rollback-on-false-pass",
                "metric": "qa_false_pass_rate",
                "comparator": "gt",
                "threshold": 0.0,
                "action": "rollback",
            }
        ],
    )

    rep_clean = _report_json(
        tmp_path / "clean_guard",
        spec_data=fp_spec,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(treatment_false_pass=True),
        recovery=_recovery_fixture(),
    )
    assert rep_clean["attribution"]["treatment"]["false_passes"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert {g["metric"]: g for g in rep_clean["guardrails"]}["qa_false_pass_rate"]["status"] == "fail"
    assert rep_clean["verdict"] == "rollback"
    assert rep_clean["uncertainty"]["missing_evidence"] == []

    rep_clean_stop = _report_json(
        tmp_path / "clean_stop",
        spec_data=stop_spec,
        pairs=_pairs_fixture(),
        attribution=_attribution_fixture(treatment_false_pass=True),
        recovery=_recovery_fixture(),
    )
    assert rep_clean_stop["stop_conditions"][0]["status"] == "triggered"
    assert rep_clean_stop["verdict"] == "rollback"

    def _mutate(mode: str) -> dict:
        attr = _attribution_fixture(treatment_false_pass=True)
        if mode == "deleted_result":
            del attr["treatment"]["runs"][0]["result"]
        elif mode == "null_result":
            attr["treatment"]["runs"][0]["result"] = None
        elif mode == "artifact_missing":
            attr["treatment"]["runs"][0]["audit"] = [{"kind": "artifact-missing", "scenario": "checkout"}]
        elif mode == "lane_commit":
            attr["treatment"]["runs"][0]["audit"] = [{"kind": "lane-commit", "scenario": None, "lane": 1, "detail": "wrong commit"}]
        return attr

    cases = (
        ("deleted_result", "missing_result_runs", "attribution:treatment-missing-result", "missing result"),
        ("null_result", "missing_result_runs", "attribution:treatment-missing-result", "missing result"),
        ("artifact_missing", "audit_gap_runs", "attribution:treatment-audit-gap", "audit gaps"),
        ("lane_commit", "audit_gap_runs", "attribution:treatment-audit-gap", "audit gaps"),
    )

    for mode, count_field, missing_tag, item_phrase in cases:
        rep_guard = _report_json(
            tmp_path / f"guard_{mode}",
            spec_data=fp_spec,
            pairs=_pairs_fixture(),
            attribution=_mutate(mode),
            recovery=_recovery_fixture(),
        )
        assert rep_guard["attribution"]["treatment"]["false_passes"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
        guard = {g["metric"]: g for g in rep_guard["guardrails"]}["qa_false_pass_rate"]
        assert guard["observed"] == 0.0
        assert guard["status"] == "insufficient"
        assert rep_guard["verdict"] == "inconclusive"
        assert "guardrail-insufficient:qa_false_pass_rate" in rep_guard["reasons"]
        assert missing_tag in rep_guard["uncertainty"]["missing_evidence"]
        assert any("treatment" in item and item_phrase in item for item in rep_guard["uncertainty"]["items"])
        assert rep_guard["attribution"]["treatment"][count_field] == 1
        assert rep_guard["uncertainty"][f"attribution_{count_field}"]["treatment"] == 1
        rendered_text = experiments_cmd.render_text(rep_guard)
        assert f"{count_field}=1" in rendered_text
        assert item_phrase in rendered_text

        rep_stop = _report_json(
            tmp_path / f"stop_{mode}",
            spec_data=stop_spec,
            pairs=_pairs_fixture(),
            attribution=_mutate(mode),
            recovery=_recovery_fixture(),
        )
        assert rep_stop["attribution"]["treatment"]["false_passes"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
        assert rep_stop["stop_conditions"][0]["observed"] == 0.0
        assert rep_stop["stop_conditions"][0]["status"] == "insufficient"
        assert rep_stop["stop_conditions"][0]["triggered"] is False
        assert "stop-condition-insufficient:rollback-on-false-pass" in rep_stop["reasons"]
        assert missing_tag in rep_stop["uncertainty"]["missing_evidence"]
        assert rep_stop["verdict"] == "inconclusive"

    rep_default_missing = _report_json(
        tmp_path / "default_spec_missing_result",
        spec_data=_spec_dict(mode="off"),
        pairs=_pairs_fixture(),
        attribution=_mutate("deleted_result"),
        recovery=_recovery_fixture(),
    )
    assert "attribution:treatment-missing-result" in rep_default_missing["uncertainty"]["missing_evidence"]
    assert any("treatment" in item and "missing result" in item for item in rep_default_missing["uncertainty"]["items"])
    assert rep_default_missing["verdict"] == "inconclusive"

    for label, mutate_second in (
        ("deleted_result", lambda run: run.pop("result")),
        ("artifact_missing", lambda run: run.__setitem__("audit", [{"kind": "artifact-missing", "scenario": "checkout"}])),
    ):
        breach_attr = _attribution_fixture(treatment_false_pass=True)
        mutate_second(breach_attr["treatment"]["runs"][1])
        rep_breach = _report_json(
            tmp_path / f"confirmed_breach_{label}",
            spec_data=fp_spec,
            pairs=_pairs_fixture(),
            attribution=breach_attr,
            recovery=_recovery_fixture(),
        )
        assert rep_breach["attribution"]["treatment"]["false_passes"] == {"numerator": 1, "denominator": 1, "rate": 1.0}
        assert {g["metric"]: g for g in rep_breach["guardrails"]}["qa_false_pass_rate"]["status"] == "fail"
        assert rep_breach["verdict"] == "rollback"

    inc_spec = _spec_dict(
        mode="off",
        extra_safety=[{"metric": "qa_false_pass_rate", "comparator": "max_increase", "threshold": 0.0, "required": True}],
    )
    for label, mutate_base, expected_tag in (
        ("deleted_result", lambda run: run.pop("result"), "attribution:baseline-missing-result"),
        ("artifact_missing", lambda run: run.__setitem__("audit", [{"kind": "artifact-missing", "scenario": "checkout"}]), "attribution:baseline-audit-gap"),
    ):
        base_attr = _attribution_fixture(treatment_false_pass=True)
        extra_b = copy.deepcopy(base_attr["baseline"]["runs"][0])
        extra_b["identity"]["run_id"] = "b5"
        extra_b_ruling = copy.deepcopy(base_attr["baseline"]["rulings"][0])
        extra_b_ruling["identity"]["run_id"] = "b5"
        base_attr["baseline"]["runs"].append(extra_b)
        base_attr["baseline"]["rulings"].append(extra_b_ruling)
        mutate_base(base_attr["baseline"]["runs"][0])
        rep_base = _report_json(
            tmp_path / f"baseline_{label}",
            spec_data=inc_spec,
            pairs=_pairs_fixture(),
            attribution=base_attr,
            recovery=_recovery_fixture(),
        )
        assert rep_base["attribution"]["baseline"]["false_passes"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
        assert {g["metric"]: g for g in rep_base["guardrails"]}["qa_false_pass_rate"]["status"] == "insufficient"
        assert expected_tag in rep_base["uncertainty"]["missing_evidence"]
        assert rep_base["verdict"] == "inconclusive"


_SAFETY = ("escaped_defect_rate", "missing_mandatory_proof_count")


def _disjoint_pairs() -> list[dict]:
    originals = _pairs_fixture()
    copies = copy.deepcopy(originals)
    for pair in originals:
        for arm in ("baseline", "treatment"):
            for metric in _SAFETY:
                del pair[arm]["outcomes"][metric]
    for pair in copies:
        pair["id"] = pair["id"].replace("#", "#safety-")
        for arm in ("baseline", "treatment"):
            pair[arm]["work_id"] = pair["id"]
            del pair[arm]["outcomes"]["first_review_approval_rate"]
    return [*originals, *copies]


def test_report_disjoint_primary_and_safety_pairs_are_inconclusive(tmp_path: Path):
    pairs = _disjoint_pairs()
    reports = [
        _report_json(tmp_path / name, spec_data=_spec_dict(), pairs=rows, attribution=_attribution_fixture(),
                     recovery=_recovery_fixture())
        for name, rows in (("forward", pairs), ("reversed", pairs[::-1]))
    ]

    for report in reports:
        assert report["verdict"] == "inconclusive"
        assert report["measured"]["matched_outcomes"]["joint_pairs"] == 0
        assert report["measured"]["matched_outcomes"]["joint_missing"] == {metric: 10 for metric in _SAFETY}
        assert report["uncertainty"]["missing_evidence"] == [f"matched_outcomes:joint-safety:{m}" for m in _SAFETY]
        assert report["reasons"] == [f"missing-evidence:matched_outcomes:joint-safety:{m}" for m in _SAFETY]
    assert reports[0]["reasons"] == reports[1]["reasons"]


def test_report_one_treatment_missing_mandatory_proof_is_not_retained(tmp_path: Path):
    pairs = _pairs_fixture()
    del pairs[3]["treatment"]["outcomes"]["missing_mandatory_proof_count"]

    report = _report_json(tmp_path, spec_data=_spec_dict(), pairs=pairs, attribution=_attribution_fixture(),
                          recovery=_recovery_fixture())

    assert report["verdict"] == "inconclusive"
    assert report["measured"]["matched_outcomes"]["joint_pairs"] == 9
    assert report["uncertainty"]["missing_evidence"] == ["matched_outcomes:joint-safety:missing_mandatory_proof_count"]


def test_report_required_failure_on_row_without_primary_still_rolls_back(tmp_path: Path):
    pairs = _pairs_fixture()
    extra = copy.deepcopy(pairs[0])
    extra["id"] = "acme/app#no-primary"
    for arm in ("baseline", "treatment"):
        extra[arm]["work_id"] = extra["id"]
        del extra[arm]["outcomes"]["first_review_approval_rate"]
    extra["treatment"]["outcomes"]["missing_mandatory_proof_count"] = 1.0

    report = _report_json(tmp_path, spec_data=_spec_dict(), pairs=[*pairs, extra],
                          attribution=_attribution_fixture(), recovery=_recovery_fixture())

    assert report["verdict"] == "rollback"
    assert "guardrail-failed:missing_mandatory_proof_count" in report["reasons"]


def test_report_without_recovery_keeps_its_missing_evidence_gate(tmp_path: Path):
    paths = _write_inputs(tmp_path, pairs=_pairs_fixture(), attribution=_attribution_fixture())
    res = _run_orch(
        ["experiments", "report", "--spec", str(paths["spec"]), "--pairs", str(paths["pairs"]),
         "--attribution", str(paths["attribution"]), "--json"]
    )

    assert res.returncode == 0, res.stderr
    report = json.loads(res.stdout)
    assert report["verdict"] == "inconclusive"
    assert report["reasons"] == ["missing-evidence:recovery"]
    assert report["measured"]["matched_outcomes"]["joint_pairs"] == 10


def test_report_joint_missing_counts_a_pair_once_per_metric(tmp_path: Path):
    spec = _spec_dict(extra_safety=[{"metric": "escaped_defect_rate", "comparator": "max", "threshold": 0.0,
                                     "required": True}])
    one_missing = _pairs_fixture()
    del one_missing[0]["treatment"]["outcomes"]["escaped_defect_rate"]

    one = _report_json(tmp_path / "one", spec_data=spec, pairs=one_missing, attribution=_attribution_fixture(),
                       recovery=_recovery_fixture())
    disjoint = _report_json(tmp_path / "disjoint", spec_data=spec, pairs=_disjoint_pairs(),
                            attribution=_attribution_fixture(), recovery=_recovery_fixture())

    assert one["measured"]["matched_outcomes"]["joint_pairs"] == 9
    assert one["measured"]["matched_outcomes"]["joint_missing"]["escaped_defect_rate"] == 1
    assert disjoint["measured"]["matched_outcomes"]["joint_missing"] == {metric: 10 for metric in _SAFETY}


def test_report_missing_joint_evidence_keeps_a_conclusive_primary_loss_a_rollback(tmp_path: Path):
    pairs = _pairs_fixture()
    for pair in pairs:
        pair["baseline"]["outcomes"]["first_review_approval_rate"] = 1
        pair["treatment"]["outcomes"]["first_review_approval_rate"] = 0
    del pairs[0]["treatment"]["outcomes"]["missing_mandatory_proof_count"]

    report = _report_json(tmp_path, spec_data=_spec_dict(), pairs=pairs, attribution=_attribution_fixture(),
                          recovery=_recovery_fixture())

    assert report["measured"]["matched_outcomes"]["joint_missing"]["missing_mandatory_proof_count"] == 1
    assert report["verdict"] == "rollback"


_RAW_OUTCOME = "raw-outcome-sentinel"


@pytest.mark.parametrize("arm", ["baseline", "treatment"])
@pytest.mark.parametrize("value", [None, [_RAW_OUTCOME], _RAW_OUTCOME])
def test_report_names_a_malformed_outcome_record_and_arm_without_a_win(tmp_path: Path, arm: str, value: object):
    pairs = _pairs_fixture()
    pairs[0][arm]["outcomes"] = value
    paths = _write_inputs(tmp_path, spec_data=_spec_dict(), pairs=pairs, attribution=_attribution_fixture(),
                          recovery=_recovery_fixture())
    args = ["experiments", "report", "--spec", str(paths["spec"]), "--pairs", str(paths["pairs"]),
            "--attribution", str(paths["attribution"]), "--recovery", str(paths["recovery"])]

    text = _run_orch(args)
    report = json.loads(_run_orch([*args, "--json"]).stdout)

    reason = f"malformed-outcomes:{pairs[0]['id']}:{arm}"
    assert text.returncode == 0, text.stderr
    assert "Traceback" not in text.stderr
    assert reason in text.stdout
    assert _RAW_OUTCOME not in text.stdout + text.stderr
    assert report["verdict"] == "inconclusive"
    assert reason in report["reasons"]
    assert {"id": pairs[0]["id"], "reason": f"malformed-outcomes:{arm}"} in report["matched_outcomes"]["excluded"]


def test_direct_scoring_excludes_null_outcomes_without_inventing_values():
    spec = parse_experiment_spec(_spec_dict())
    control = experiment_score.score(spec, _pairs_fixture())
    broken = _pairs_fixture()
    broken[0]["treatment"]["outcomes"] = None
    broken[1]["baseline"]["outcomes"] = None
    broken[1]["treatment"]["outcomes"] = None
    untouched = experiment_score.score(spec, _pairs_fixture()[2:])

    result = experiment_score.score(spec, broken)

    assert control["verdict"] == "retain"
    assert result["excluded"] == [
        {"id": broken[0]["id"], "reason": "malformed-outcomes:treatment"},
        {"id": broken[1]["id"], "reason": "malformed-outcomes:baseline,treatment"},
    ]
    assert result["primary_outcome"]["effect"] == untouched["primary_outcome"]["effect"]
    assert result["primary_outcome"]["missing"] == {"baseline": 0, "treatment": 0}
    assert all(guard["status"] == "pass" for guard in result["guardrails"])
    assert result["verdict"] == "inconclusive"
    assert result["reasons"] == [
        f"malformed-outcomes:{broken[0]['id']}:treatment",
        f"malformed-outcomes:{broken[1]['id']}:baseline,treatment",
    ]
