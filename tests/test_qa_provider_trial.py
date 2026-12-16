import hashlib
import json
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from lib.factory_md import load_factory_md
from lib.qa_provider_eval import grading_rules_hash, scenario_bundle_hash
from lib.qa_storage import BUNDLE_CAP, RESULT_CAP
from lib.redact import redact
from scripts import qa_dashboard_reset as dashboard, qa_provider_trial as trial

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/qa_provider_trial"


def test_manifest_cli_freezes_the_whole_comparison(tmp_path):
    command = [sys.executable, "-B", ROOT / "scripts/qa_provider_trial.py", "manifest", "--format", "json"]
    output = subprocess.check_output(command, cwd=tmp_path, text=True)
    assert output == trial.render(trial.build_manifest()) + "\n"
    assert redact(output) == output
    assert not list(tmp_path.iterdir())
    data = json.loads(output)
    digest = data.pop("manifest_digest")
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    assert digest.replace(":", "") == hashlib.sha256(canonical).hexdigest()
    assert digest == (FIXTURES / "manifest.sha256").read_text().strip()


def test_manifest_arms_share_one_blinded_dashboard_assignment():
    manifest = trial.build_manifest()
    qa = load_factory_md(ROOT / "factory.md")[0].qa
    assert [arm.provider for arm in manifest.arms] == [runner.name for runner in qa.runners]
    assert all(arm.model and arm.version and not arm.docker_available for arm in manifest.arms)
    work = manifest.assignment
    assert all(set(arm.parity_gaps) == {f"{cap} unverified" for cap in work.tool_capabilities}
               for arm in manifest.arms)
    with pytest.raises(FrozenInstanceError):
        work.timeout_seconds = 1
    assert work.boot.replace("$QA_LANE_DIR", "/tmp/factory-qa-lane") == qa.lane.boot
    origin = f"http://{work.origin_host}:{work.origin_port}"
    assert origin + "/" == qa.lane.base_url
    assert tuple(step.replace("$ORIGIN", origin) for step in work.doctor) == qa.lane.doctor
    assert work.timeout_seconds == qa.timeout_minutes * 60
    assert (work.proof_budget.bundle_bytes, work.proof_budget.result_bytes) == (BUNDLE_CAP, RESULT_CAP)
    assert work.proof_budget.asked[0].id == work.scenarios[0].id
    payload = manifest.blinded_case_payload()
    assert payload["case_bundle_hash"].replace(":", "") == scenario_bundle_hash(work.scenarios)
    assert payload["grading_rules_hash"].replace(":", "") == grading_rules_hash(work.grading_rules)
    assert {"revision", "base_commit", "scenarios", "browser", "tool_capabilities", "data_reset",
            "boot", "doctor", "timeout_seconds", "proof_budget"} <= payload.keys()
    assert all(hint not in json.dumps(payload) for hint in (
        "claude", "cursor", "judged_by", "expected", "order", "PASS", "FAIL", '"clean"', "doctor_status",
        "seeded-defect", "unavailable-env", "Publish QA evidence",
    ))


def test_manifest_controls_against_a_reset_dashboard(tmp_path):
    from lib import qa_fixture_db

    controls = json.loads((FIXTURES / "controls.json").read_text())
    manifest = trial.build_manifest()
    assert [case.kind for case in manifest.cases] == list(controls)
    assert len({case.case_id for case in manifest.cases}) == 3
    env = {"HOME": str(tmp_path / "home")}
    handle = dashboard.seed(tmp_path / "lane", "dashboard", "trial", env)
    repo, issue = manifest.assignment.ticket.split("#")
    for case in manifest.cases:
        dashboard.reset(handle, env)
        assert case.judged_by == "trial-author"
        if case.title_override is not None:
            with qa_fixture_db.open_readwrite(handle, env=env) as conn, conn:
                conn.execute("UPDATE feeder_items SET title = ? WHERE repo = ? AND issue = ?",
                             (case.title_override, repo, issue))
        title = dashboard._title(handle, repo) if case.doctor_status == 200 else None
        assert dict(doctor_status=case.doctor_status, title=title, result=case.expected_result,
                    cause=case.expected_cause) == controls[case.kind]
    dashboard.reset(handle, env)


@pytest.mark.parametrize("private", [
    "ghp_" + "x" * 24, "/Users/private/work", "/home/private/work", "https://example.org", "internal/path",
])
def test_manifest_rejects_private_values_without_echoing_them(private):
    manifest = trial.build_manifest()
    left, right = manifest.arms
    for changed in (replace(left, model=private), replace(left, version=private),
                    replace(left, parity_gaps=(private,))):
        with pytest.raises(ValueError, match="^unsafe") as exc:
            trial.render(replace(manifest, arms=(changed, right)))
        assert private not in str(exc.value)


@pytest.mark.parametrize("args", [["manifest"], ["manifest", "--format", "/Users/private/work"]])
def test_manifest_cli_refuses_unsafe_output_before_printing(monkeypatch, capsys, args):
    manifest = trial.build_manifest()
    work = replace(manifest.assignment, boot="run /Users/private/boot")
    monkeypatch.setattr(trial, "build_manifest", lambda: replace(manifest, assignment=work))
    with pytest.raises(SystemExit) as error:
        trial.main(args)
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out and "private" not in output.err


def test_manifest_observed_parity_gap_changes_digest():
    manifest = trial.build_manifest()
    left, right = manifest.arms
    changed = replace(right, parity_gaps=("browser diagnostics unavailable",))
    updated = replace(manifest, arms=(left, changed))
    assert updated.blinded_case_payload() == manifest.blinded_case_payload()
    result = json.loads(trial.render(updated))
    assert result["arms"][1]["parity_gaps"] == ["browser diagnostics unavailable"]
    assert result["manifest_digest"] != json.loads(trial.render(manifest))["manifest_digest"]
