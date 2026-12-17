import hashlib
import itertools
import json
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
from dataclasses import FrozenInstanceError, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest

from lib import qa_env_manifest, qa_evidence, qa_fixture_db, qa_provider_eval
from lib.factory_md import load_factory_md
from lib.qa_attribution import Attribution
from lib.qa_audit import AskedScenario
from lib.qa_fixture_db import FixtureRefused
from lib.qa_provider_eval import GradingRules, ImmutableScenarioCase, grading_rules_hash, scenario_bundle_hash
from lib.qa_runners import Lane, RunnerOutage
from lib.qa_runners.claude_cloud import ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import CursorCloudRunner
from lib.qa_storage import BUNDLE_CAP, BUNDLE_NAME, PASS_OUTPUT, RESULT_CAP, RESULT_NAME, lane_prefix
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
    # The frozen benchmark keeps its original arm order across routing changes.
    assert [arm.provider for arm in manifest.arms] == ["claude-cloud", "cursor-cloud"]
    assert sorted(arm.provider for arm in manifest.arms) == sorted(runner.name for runner in qa.runners)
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


def test_rehearse_drives_real_cloud_adapters_through_collection_audit_and_attribution(tmp_path):
    for name in ("claude_transport.json", "cursor_transport.json"):
        raw = (FIXTURES / name).read_text(encoding="utf-8")
        assert redact(raw) == raw
        assert not re.search(r"/(?:Users|home|root)/|~/", raw)

    manifest = trial.build_manifest()
    ledger = trial.rehearse(manifest, root=tmp_path / "trial", fixtures_dir=FIXTURES)

    assert ledger.manifest_digest == (FIXTURES / "manifest.sha256").read_text().strip()
    assert len(ledger.arm_records) == 6
    assert len(ledger.jobs) == 6
    assert len(ledger.qa_runs) == 6
    assert len(ledger.evidence) == 6
    assert len(ledger.manifests) == 6
    assert len(ledger.truth) == 6

    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}
    for provider in ("claude-cloud", "cursor-cloud"):
        clean = by_key[("01", provider)]
        assert clean.decision == "PASS"
        assert clean.audit_clean is True
        assert clean.attribution_cause == "verified"
        assert clean.manifest_parity is True
        assert clean.observations_complete is True
        assert clean.evidence_state == "collected"
        assert clean.stopped is True

        defect = by_key[("02", provider)]
        assert defect.decision == "FAIL"
        assert defect.audit_clean is True
        assert defect.attribution_cause == "product-defect"
        assert defect.attribution_role == "builder"
        assert defect.manifest_parity is True
        assert defect.evidence_state == "collected"
        assert defect.stopped is True

        unavailable = by_key[("03", provider)]
        assert unavailable.decision == "BLOCKED"
        assert unavailable.attribution_cause == "setup-failure"
        assert unavailable.attribution_role == "lane-operator"
        assert unavailable.manifest_parity is False
        assert unavailable.stopped is True

    assert by_key[("01", "claude-cloud")].adapter_version == "claude-2.1.323"
    assert by_key[("01", "cursor-cloud")].adapter_version == "cursor-api-v1"

    defect_lanes = [row for row in ledger.qa_lanes if row["run_id"] == by_key[("02", "claude-cloud")].run_id]
    assert [row["kind"] for row in defect_lanes] == ["head", "regression"]

    unavailable_manifests = [m for m in ledger.manifests if m["run_id"] in {
        by_key[("03", "claude-cloud")].run_id, by_key[("03", "cursor-cloud")].run_id
    }]
    assert all(m["untestable"]["ticket-band"]["app services"] == "unavailable" for m in unavailable_manifests)

    candidates = [
        qa_provider_eval.candidate_from_rows(job, run, truth_result=case.expected_result)
        for job, run in zip(ledger.jobs, ledger.qa_runs)
        for case in manifest.cases
        if run["ticket_id"].endswith(f"-case-{case.case_id}")
    ]
    matched = qa_provider_eval.compare_matched_pairs(candidates)
    assert matched.coverage_runs == 6
    assert matched.comparable_pairs == 2
    assert matched.agreed_pairs == 2


def test_rehearse_counterbalances_arm_order_and_blinds_briefs(tmp_path):
    manifest = trial.build_manifest()
    ledger = trial.rehearse(manifest, root=tmp_path / "trial", fixtures_dir=FIXTURES)

    assert [entry["order"] for entry in ledger.execution_order] == [
        ["claude-cloud", "cursor-cloud"],
        ["cursor-cloud", "claude-cloud"],
        ["claude-cloud", "cursor-cloud"],
    ]

    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}
    assert by_key[("01", "claude-cloud")].arm == "primary"
    assert by_key[("01", "cursor-cloud")].arm == "shootout"
    assert by_key[("02", "cursor-cloud")].arm == "primary"
    assert by_key[("02", "claude-cloud")].arm == "shootout"
    assert by_key[("03", "claude-cloud")].arm == "primary"
    assert by_key[("03", "cursor-cloud")].arm == "shootout"

    forbidden_common = (
        "judged_by", "expected", "primary", "shootout", "order",
        "PASS", "FAIL", '"clean"', "seeded-defect", "unavailable-env",
        "doctor_status", "Publish QA evidence",
    )
    for case in manifest.cases:
        claude_rec = by_key[(case.case_id, "claude-cloud")]
        cursor_rec = by_key[(case.case_id, "cursor-cloud")]
        claude_brief = ledger.delivered_briefs[(case.case_id, "claude-cloud")]
        cursor_brief = ledger.delivered_briefs[(case.case_id, "cursor-cloud")]
        for hint in (*forbidden_common, "cursor", cursor_rec.run_id):
            assert hint not in claude_brief
        for hint in (*forbidden_common, "claude", claude_rec.run_id):
            assert hint not in cursor_brief


def test_rehearse_isolates_scratch_roots_dbs_and_production_state(tmp_path):
    manifest = trial.build_manifest()
    prod_dir = tmp_path / "prod-state"
    prod_dir.mkdir()
    prod_db = prod_dir / "orch.db"
    prod_db.write_bytes(b"prod-sentinel-bytes")
    env = {"HOME": str(tmp_path / "home"), "ORCH_DB": str(prod_db)}

    factory_before = (ROOT / "factory.md").read_bytes()
    orch_before = (ROOT / "orch.yml").read_bytes()

    ledger = trial.rehearse(manifest, root=tmp_path / "trial", fixtures_dir=FIXTURES, env=env)

    assert prod_db.read_bytes() == b"prod-sentinel-bytes"
    assert (ROOT / "factory.md").read_bytes() == factory_before
    assert (ROOT / "orch.yml").read_bytes() == orch_before

    seen_paths: set[str] = set()
    for rec in ledger.arm_records:
        assert rec.db_isolated is True
        assert rec.db_reset_verified is True
        db_dir, runner_dir, evidence_dir = ledger.scratch_paths[(rec.case_id, rec.provider)]
        assert (Path(db_dir) / "orch.db").is_file()
        assert list((Path(runner_dir) / "lanes").glob("*.json"))
        assert list(Path(evidence_dir).rglob("manifest.json"))
        assert seen_paths.isdisjoint((db_dir, runner_dir, evidence_dir))
        seen_paths.update((db_dir, runner_dir, evidence_dir))

    with pytest.raises((ValueError, FixtureRefused)):
        trial.rehearse(manifest, root=prod_dir / "nested-trial", fixtures_dir=FIXTURES, env=env)


def test_rehearse_retains_failed_launches_missing_results_and_pending_bundles_in_ledger(tmp_path):
    manifest = trial.build_manifest()
    overrides = {
        ("01", "claude-cloud"): trial.ArmFault(launch_error="simulated cloud outage"),
        ("02", "cursor-cloud"): trial.ArmFault(missing_result=True),
        ("03", "claude-cloud"): trial.ArmFault(missing_bundle=True),
    }
    ledger = trial.rehearse(
        manifest,
        root=tmp_path / "trial-a",
        fixtures_dir=FIXTURES,
        arm_overrides=overrides,
    )

    assert len(ledger.arm_records) == 6
    assert len(ledger.jobs) == 6
    assert len(ledger.qa_runs) == 6
    assert len(ledger.evidence) == 6

    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}

    launch_fail = by_key[("01", "claude-cloud")]
    assert launch_fail.evidence_state == "launch-failed"
    assert launch_fail.launch_error is not None
    assert launch_fail.decision == "BLOCKED"
    assert by_key[("01", "cursor-cloud")].decision == "PASS"

    missing_res = by_key[("02", "cursor-cloud")]
    assert missing_res.evidence_state == "missing-result"
    assert missing_res.decision == "BLOCKED"
    assert missing_res.audit_clean is False
    assert by_key[("02", "claude-cloud")].decision == "FAIL"
    assert by_key[("02", "claude-cloud")].attribution_cause == "product-defect"

    ambiguous_pending = by_key[("03", "claude-cloud")]
    assert ambiguous_pending.evidence_state == "pending-bundle"
    assert ambiguous_pending.decision == "BLOCKED"
    assert ambiguous_pending.attribution_cause == "unknown"
    assert by_key[("03", "cursor-cloud")].decision == "BLOCKED"
    assert by_key[("03", "cursor-cloud")].attribution_cause == "setup-failure"

    pending_ledger = trial.rehearse(
        manifest,
        root=tmp_path / "trial-b",
        fixtures_dir=FIXTURES,
        arm_overrides={
            ("01", "cursor-cloud"): trial.ArmFault(missing_bundle=True),
            ("02", "cursor-cloud"): trial.ArmFault(launch_error="simulated cursor 503"),
        },
    )
    by_key_b = {(rec.case_id, rec.provider): rec for rec in pending_ledger.arm_records}
    pending_clean = by_key_b[("01", "cursor-cloud")]
    assert pending_clean.evidence_state == "pending-bundle"
    assert pending_clean.decision == "BLOCKED"
    assert pending_clean.attribution_cause == "invalid-evidence"
    assert pending_clean.attribution_role == "qa"
    cursor_fail = by_key_b[("02", "cursor-cloud")]
    assert cursor_fail.evidence_state == "launch-failed"
    assert cursor_fail.launch_error is not None
    assert cursor_fail.decision == "BLOCKED"


def test_rehearse_cli_and_no_github_network_or_gate_side_effects(tmp_path, monkeypatch):
    real_connect = socket.create_connection

    def loopback_only(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise AssertionError(f"outbound non-loopback network blocked: {host}")
        return real_connect(address, *args, **kwargs)

    def no_subprocess(*args, **kwargs):
        raise AssertionError(f"unexpected subprocess invocation: {args}")

    monkeypatch.setattr(socket, "create_connection", loopback_only)
    monkeypatch.setattr(subprocess, "run", no_subprocess)
    monkeypatch.setattr(subprocess, "Popen", no_subprocess)

    ledger = trial.rehearse(trial.build_manifest(), root=tmp_path / "inproc", fixtures_dir=FIXTURES)
    assert len(ledger.arm_records) == 6
    assert ledger.gate_effect == "none"
    assert ledger.github_comments == 0

    monkeypatch.undo()
    cli_cwd = tmp_path / "cli"
    cli_cwd.mkdir()
    command = [sys.executable, "-B", ROOT / "scripts/qa_provider_trial.py", "rehearse", "--format", "json"]
    output = subprocess.check_output(command, cwd=cli_cwd, text=True)
    assert redact(output) == output
    assert not re.search(r"/(?:Users|home|root)/|~/", output)
    assert not list(cli_cwd.iterdir())
    data = json.loads(output)
    assert data["manifest_digest"] == (FIXTURES / "manifest.sha256").read_text().strip()
    assert len(data["arm_records"]) == 6
    assert len(data["manifests"]) == 6
    assert data["gate_effect"] == "none"
    assert data["github_comments"] == 0


def test_rehearse_scores_each_arm_from_its_own_collected_evidence(tmp_path):
    fixtures = tmp_path / "fixtures-boot"
    fixtures.mkdir()
    shutil.copy(FIXTURES / "claude_transport.json", fixtures / "claude_transport.json")
    cursor_doc = json.loads((FIXTURES / "cursor_transport.json").read_text(encoding="utf-8"))
    cursor_doc["probes"]["clean"] = cursor_doc["probes"]["unavailable-env"]
    cursor_doc["browser_reports"]["clean"] = cursor_doc["browser_reports"]["unavailable-env"]
    (fixtures / "cursor_transport.json").write_text(json.dumps(cursor_doc), encoding="utf-8")

    manifest = trial.build_manifest()
    ledger = trial.rehearse(manifest, root=tmp_path / "trial-boot", fixtures_dir=fixtures)
    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}

    claude_01 = by_key[("01", "claude-cloud")]
    assert claude_01.decision == "PASS"
    assert claude_01.attribution_cause == "verified"
    assert claude_01.manifest_parity is True

    cursor_01 = by_key[("01", "cursor-cloud")]
    assert cursor_01.decision == "BLOCKED"
    assert cursor_01.attribution_cause == "setup-failure"
    assert cursor_01.attribution_role == "lane-operator"
    assert cursor_01.manifest_parity is False

    classified_by_run = {entry.identity.run_id: entry for entry in ledger.evidence}
    cursor_pred = classified_by_run[cursor_01.run_id].scenarios["ticket-band"]
    assert isinstance(cursor_pred, Attribution) and cursor_pred.inconclusive is True
    assert classified_by_run[claude_01.run_id].scenarios["ticket-band"] == "verified"

    candidates = [
        qa_provider_eval.candidate_from_rows(job, run, truth_result=case.expected_result)
        for job, run in zip(ledger.jobs, ledger.qa_runs)
        for case in manifest.cases
        if run["ticket_id"].endswith(f"-case-{case.case_id}")
    ]
    matched = qa_provider_eval.compare_matched_pairs(candidates)
    assert matched.coverage_runs == 6
    assert matched.comparable_pairs == 1
    assert matched.agreed_pairs == 1

    fixtures_browser = tmp_path / "fixtures-browser"
    fixtures_browser.mkdir()
    shutil.copy(FIXTURES / "cursor_transport.json", fixtures_browser / "cursor_transport.json")
    claude_doc = json.loads((FIXTURES / "claude_transport.json").read_text(encoding="utf-8"))
    claude_doc["browser_reports"]["clean"] = claude_doc["browser_reports"]["unavailable-env"]
    (fixtures_browser / "claude_transport.json").write_text(json.dumps(claude_doc), encoding="utf-8")

    ledger_browser = trial.rehearse(manifest, root=tmp_path / "trial-browser", fixtures_dir=fixtures_browser)
    by_key_b = {(rec.case_id, rec.provider): rec for rec in ledger_browser.arm_records}
    assert by_key_b[("01", "claude-cloud")].decision == "BLOCKED"
    assert by_key_b[("01", "claude-cloud")].attribution_cause != "verified"
    assert by_key_b[("01", "cursor-cloud")].decision == "PASS"
    assert by_key_b[("01", "cursor-cloud")].attribution_cause == "verified"


def test_rehearse_ignores_http_proxy_env_and_keeps_traffic_on_loopback(tmp_path, monkeypatch):
    real_connect = socket.create_connection

    def loopback_only(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise AssertionError(f"outbound non-loopback network blocked: {host}")
        return real_connect(address, *args, **kwargs)

    for var in ("NO_PROXY", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:8080")
    monkeypatch.setattr(socket, "create_connection", loopback_only)

    ledger = trial.rehearse(trial.build_manifest(), root=tmp_path / "proxy-invalid", fixtures_dir=FIXTURES)
    assert len(ledger.arm_records) == 6

    recorded_proxy_requests: list[str] = []

    class _RecordingProxy(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _record(self) -> None:
            recorded_proxy_requests.append(f"{self.command} {self.path}")
            self.send_response(502)
            self.end_headers()

        do_GET = _record
        do_POST = _record

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingProxy)
    proxy.daemon_threads = True
    thread = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
        monkeypatch.setenv("http_proxy", proxy_url)
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        ledger_local = trial.rehearse(trial.build_manifest(), root=tmp_path / "proxy-local", fixtures_dir=FIXTURES)
        assert len(ledger_local.arm_records) == 6
        assert recorded_proxy_requests == []
    finally:
        proxy.shutdown()
        proxy.server_close()
        thread.join(timeout=2.0)


@pytest.mark.parametrize(
    ("runner_cls", "failing_provider", "healthy_provider"),
    [
        (CursorCloudRunner, "cursor-cloud", "claude-cloud"),
        (ClaudeCloudRunner, "claude-cloud", "cursor-cloud"),
    ],
)
def test_rehearse_retains_preflight_outage_arms_and_continues_comparison(
    tmp_path, runner_cls, failing_provider, healthy_provider,
):
    with mock.patch.object(runner_cls, "ping", side_effect=RunnerOutage("synthetic preflight outage")):
        ledger = trial.rehearse(trial.build_manifest(), root=tmp_path / failing_provider, fixtures_dir=FIXTURES)

    assert len(ledger.arm_records) == 6
    assert len(ledger.jobs) == 6
    assert len(ledger.qa_runs) == 6
    assert len(ledger.evidence) == 6
    assert len(ledger.manifests) == 6
    assert len(ledger.truth) == 6
    assert json.loads(trial.render_ledger(ledger))["gate_effect"] == "none"

    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}
    for case_id in ("01", "02", "03"):
        failed = by_key[(case_id, failing_provider)]
        assert failed.decision == "BLOCKED"
        assert failed.evidence_state == "launch-failed"
        assert failed.launch_error == "synthetic preflight outage"
        assert failed.observations_complete is False
        assert failed.manifest_parity is False

    assert by_key[("01", healthy_provider)].decision == "PASS"
    assert by_key[("01", healthy_provider)].attribution_cause == "verified"
    assert by_key[("02", healthy_provider)].decision == "FAIL"
    assert by_key[("02", healthy_provider)].attribution_cause == "product-defect"
    assert by_key[("03", healthy_provider)].decision == "BLOCKED"
    assert by_key[("03", healthy_provider)].attribution_cause == "setup-failure"


def test_rehearse_requires_assigned_navigation_and_browser_listeners(tmp_path):
    manifest = trial.build_manifest()

    fixtures_empty = tmp_path / "fixtures-empty-browser"
    fixtures_empty.mkdir()
    shutil.copy(FIXTURES / "claude_transport.json", fixtures_empty / "claude_transport.json")
    cursor_doc = json.loads((FIXTURES / "cursor_transport.json").read_text(encoding="utf-8"))
    cursor_doc["browser_reports"]["clean"]["expected"] = []
    cursor_doc["browser_reports"]["clean"]["observed"] = []
    cursor_doc["browser_reports"]["clean"]["instrumentation"] = {}
    (fixtures_empty / "cursor_transport.json").write_text(json.dumps(cursor_doc), encoding="utf-8")

    ledger = trial.rehearse(manifest, root=tmp_path / "trial-empty", fixtures_dir=fixtures_empty)
    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}
    assert by_key[("01", "claude-cloud")].decision == "PASS"
    assert by_key[("01", "claude-cloud")].attribution_cause == "verified"

    cursor_01 = by_key[("01", "cursor-cloud")]
    assert cursor_01.decision == "BLOCKED"
    assert cursor_01.attribution_cause == "unknown"
    classified_by_run = {entry.identity.run_id: entry for entry in ledger.evidence}
    cursor_pred = classified_by_run[cursor_01.run_id].scenarios["ticket-band"]
    assert isinstance(cursor_pred, Attribution) and cursor_pred.inconclusive is True

    candidates = [
        qa_provider_eval.candidate_from_rows(job, run, truth_result=case.expected_result)
        for job, run in zip(ledger.jobs, ledger.qa_runs)
        for case in manifest.cases
        if run["ticket_id"].endswith(f"-case-{case.case_id}")
    ]
    matched = qa_provider_eval.compare_matched_pairs(candidates)
    assert matched.comparable_pairs == 1
    assert matched.agreed_pairs == 1

    scenarios = [
        ("no-nav-measured", "clean", lambda r: (r.__setitem__("expected", []), r.__setitem__("observed", []))),
        ("listener-unavailable", "clean", lambda r: r["instrumentation"].__setitem__("console", "unavailable")),
        ("console-error", "clean", lambda r: r["observed"].append({"at_ms": 50, "kind": "console", "level": "error"})),
        ("defect-empty", "seeded-defect", lambda r: (r.__setitem__("expected", []), r.__setitem__("observed", []), r.__setitem__("instrumentation", {}))),
    ]
    for label, case_kind, mutate in scenarios:
        fdir = tmp_path / f"fixtures-{label}"
        fdir.mkdir()
        shutil.copy(FIXTURES / "claude_transport.json", fdir / "claude_transport.json")
        doc = json.loads((FIXTURES / "cursor_transport.json").read_text(encoding="utf-8"))
        mutate(doc["browser_reports"][case_kind])
        (fdir / "cursor_transport.json").write_text(json.dumps(doc), encoding="utf-8")

        sub_ledger = trial.rehearse(manifest, root=tmp_path / f"trial-{label}", fixtures_dir=fdir)
        sub_by_key = {(rec.case_id, rec.provider): rec for rec in sub_ledger.arm_records}
        case_id = "01" if case_kind == "clean" else "02"
        assert sub_by_key[(case_id, "cursor-cloud")].decision == "BLOCKED", label
        assert sub_by_key[(case_id, "cursor-cloud")].attribution_cause == "unknown", label
        assert sub_by_key[(case_id, "claude-cloud")].decision == ("PASS" if case_id == "01" else "FAIL"), label


def test_rehearse_keeps_base_lane_evidence_separate_from_head_revision(tmp_path):
    manifest = trial.build_manifest()

    fixtures_mutated = tmp_path / "fixtures-head-duration"
    fixtures_mutated.mkdir()
    shutil.copy(FIXTURES / "claude_transport.json", fixtures_mutated / "claude_transport.json")
    cursor_doc = json.loads((FIXTURES / "cursor_transport.json").read_text(encoding="utf-8"))
    cursor_doc["browser_reports"]["seeded-defect"]["duration_ms"] = 7345
    (fixtures_mutated / "cursor_transport.json").write_text(json.dumps(cursor_doc), encoding="utf-8")

    root = tmp_path / "trial-head-duration"
    ledger = trial.rehearse(manifest, root=root, fixtures_dir=fixtures_mutated)
    by_key = {(rec.case_id, rec.provider): rec for rec in ledger.arm_records}
    cursor_02 = by_key[("02", "cursor-cloud")]
    assert cursor_02.decision == "FAIL"
    assert cursor_02.audit_clean is True
    assert cursor_02.attribution_cause == "product-defect"

    ev_root = root / "trial-02-cursor-cloud" / "evidence" / "maxharris1" / "factory" / "4-case-02" / cursor_02.run_id
    head_events = json.loads((ev_root / "lane-1" / "browser-events.json").read_text(encoding="utf-8"))
    base_events = json.loads((ev_root / "lane-2" / "browser-events.json").read_text(encoding="utf-8"))
    head_manifest = json.loads((ev_root / "lane-1" / "manifest.json").read_text(encoding="utf-8"))
    base_manifest = json.loads((ev_root / "lane-2" / "manifest.json").read_text(encoding="utf-8"))

    assert head_manifest["commit"] == manifest.assignment.revision
    assert base_manifest["commit"] == manifest.assignment.base_commit
    assert head_events["duration_ms"] == 7345
    assert base_events["duration_ms"] != 7345

    head_hashes = {entry["path"]: entry["sha256"] for entry in head_manifest["files"]}
    base_hashes = {entry["path"]: entry["sha256"] for entry in base_manifest["files"]}
    for artifact in ("browser-events.json", "after-screenshot.png", "pass-test-output.txt"):
        assert head_hashes[artifact] != base_hashes[artifact], artifact

    cursor_02_lanes = [row for row in ledger.qa_lanes if row["run_id"] == cursor_02.run_id]
    assert [row["kind"] for row in cursor_02_lanes] == ["head", "regression"]
    assert cursor_02_lanes[0]["agent_id"] != cursor_02_lanes[1]["agent_id"]

    fixtures_no_base = tmp_path / "fixtures-no-base"
    fixtures_no_base.mkdir()
    shutil.copy(FIXTURES / "claude_transport.json", fixtures_no_base / "claude_transport.json")
    cursor_no_base = json.loads((FIXTURES / "cursor_transport.json").read_text(encoding="utf-8"))
    cursor_no_base.pop("base_browser_reports", None)
    (fixtures_no_base / "cursor_transport.json").write_text(json.dumps(cursor_no_base), encoding="utf-8")

    ledger_no_base = trial.rehearse(manifest, root=tmp_path / "trial-no-base", fixtures_dir=fixtures_no_base)
    by_key_nb = {(rec.case_id, rec.provider): rec for rec in ledger_no_base.arm_records}
    assert by_key_nb[("02", "cursor-cloud")].decision == "BLOCKED"
    assert by_key_nb[("02", "cursor-cloud")].attribution_cause == "unknown"
    assert by_key_nb[("02", "claude-cloud")].decision == "FAIL"
    assert by_key_nb[("02", "claude-cloud")].attribution_cause == "product-defect"

    fixtures_base_boot = tmp_path / "fixtures-base-boot"
    fixtures_base_boot.mkdir()
    shutil.copy(FIXTURES / "cursor_transport.json", fixtures_base_boot / "cursor_transport.json")
    claude_base_boot = json.loads((FIXTURES / "claude_transport.json").read_text(encoding="utf-8"))
    claude_base_boot["base_probes"] = {"seeded-defect": claude_base_boot["probes"]["unavailable-env"]}
    (fixtures_base_boot / "claude_transport.json").write_text(json.dumps(claude_base_boot), encoding="utf-8")

    ledger_base_boot = trial.rehearse(manifest, root=tmp_path / "trial-base-boot", fixtures_dir=fixtures_base_boot)
    by_key_bb = {(rec.case_id, rec.provider): rec for rec in ledger_base_boot.arm_records}
    assert by_key_bb[("02", "claude-cloud")].decision == "BLOCKED"
    assert by_key_bb[("02", "claude-cloud")].attribution_cause == "setup-failure"
    assert by_key_bb[("02", "cursor-cloud")].decision == "FAIL"
    assert by_key_bb[("02", "cursor-cloud")].attribution_cause == "product-defect"


def test_evaluate_cli_scores_paired_controls_and_prints_offline_runbook(tmp_path):
    command = [sys.executable, "-B", ROOT / "scripts/qa_provider_trial.py", "evaluate",
               "--format", "json", "--fixtures", FIXTURES]
    output = subprocess.check_output(command, cwd=tmp_path, text=True)
    assert not list(tmp_path.iterdir())
    assert redact(output) == output
    assert all(private not in output for private in (str(tmp_path), "run-01-", "agent_id", "ticket title showed"))
    data = json.loads(output)
    assert data["manifest_digest"] == (FIXTURES / "manifest.sha256").read_text().strip()
    assert data["coverage_runs"] == 6
    assert data["comparable_pairs"] == data["agreed_pairs"] == 2
    assert data["excluded"]["incomplete-result"] == 2
    assert data["paired"]["design"] == "paired"
    assert data["paired"]["verdict"] == "inconclusive"
    assert data["paired"]["favors"] is None
    for provider in ("claude-cloud", "cursor-cloud"):
        score = data["providers"][provider]
        assert score["detection"] == "1/1"
        assert score["unsupported_findings"] == "0/1"
        assert score["false_passes"] == "0/1"
        assert score["matched_accuracy"] == "2/2"
        assert score["first_return"] == "2/3"
        assert score["evidence_valid"] == "2/2"
        assert score["reproducible_evidence"] == "2/3"
        assert score["confusion"]["setup-failure"] == {"setup-failure": 1}
    runbook = data["operator_runbook"]
    assert runbook["readiness"] and runbook["stop_conditions"]
    assert runbook["default_launches"] == 0
    assert runbook["max_launches_per_provider"] == 1
    assert "explicit operator opt-in" in runbook["opt_in"] and "approval" in runbook["opt_in"]
    assert "Count failed starts" in runbook["budget"]
    assert "No retries" in runbook["budget"]


def test_evaluate_missing_bundle_and_failed_boot_stay_with_assigned_provider(tmp_path):
    manifest = trial.build_manifest()
    ledger = trial.rehearse(manifest, root=tmp_path, arm_overrides={
        ("01", "cursor-cloud"): trial.ArmFault(missing_bundle=True),
        ("02", "cursor-cloud"): trial.ArmFault(launch_error="boot-failed"),
    })
    result = trial.evaluate(manifest, replace(ledger, evidence=ledger.evidence[::-1]))
    assert result.comparable_pairs == 0
    failed = result.providers["cursor-cloud"]
    assert failed.launch_failures == 1
    assert failed.audit_gaps == 2
    assert failed.confusion["verified"] == {"invalid-evidence": 1}
    assert failed.confusion["setup-failure"] == {"setup-failure": 1}
    assert failed.evidence_valid == "0/0"
    assert failed.reproducible_evidence == "0/3"
    assert failed.detection == "0/1"
    assert failed.first_return == "0/3"
    assert failed.false_passes == failed.false_failures == "0/0"
    assert failed.unsupported_findings == "0/1"
    peer = result.providers["claude-cloud"]
    assert peer.launch_failures == peer.audit_gaps == 0
    assert peer.false_passes == peer.false_failures == "0/1"
    assert peer.evidence_valid == "2/2"
    assert peer.reproducible_evidence == "2/3"
    assert peer.detection == "1/1"
    assert "boot-failed" not in trial.render_evaluation(result)
    with pytest.raises(ValueError, match="manifest"):
        trial.evaluate(manifest, replace(ledger, manifest_digest="wrong"))


def test_evaluate_counts_unsupported_findings_and_requires_reset_for_reproducibility(tmp_path):
    manifest = trial.build_manifest()
    disputed = replace(manifest.cases[1], expected_result="PASS", expected_cause="verified")
    manifest = replace(manifest, cases=(disputed,))
    ledger = trial.rehearse(manifest, root=tmp_path)
    first, second = ledger.arm_records
    result = trial.evaluate(manifest, replace(ledger, arm_records=(replace(first, db_reset_verified=False), second)))
    score = result.providers[first.provider]
    assert score.unsupported_findings == score.false_failures == "1/1"
    assert score.detection == "0/0"
    assert score.reproducible_evidence == "0/1"
    assert result.providers[second.provider].reproducible_evidence == "1/1"
    assert next(e.delta for e in result.paired.effects if e.metric == "evidence_valid") == -1
    with pytest.raises(ValueError, match="truth"):
        trial.evaluate(manifest, replace(ledger, truth=(replace(ledger.truth[0], result="FAIL"), ledger.truth[1])))


def test_evaluate_rejects_swapped_provider_labels_on_evidence_alone(tmp_path):
    manifest = trial.build_manifest()
    manifest = replace(manifest, cases=manifest.cases[:1])
    ledger = trial.rehearse(manifest, root=tmp_path)
    left, right = ledger.evidence
    swapped = (replace(left, runner=right.runner), replace(right, runner=left.runner))
    with pytest.raises(ValueError, match="provider mismatch"):
        trial.evaluate(manifest, replace(ledger, evidence=swapped))


def test_evaluate_always_pass_without_bundle_cannot_claim_a_verdict(tmp_path):
    manifest = trial.build_manifest()
    manifest = replace(manifest, cases=(manifest.cases[1],))
    ledger = trial.rehearse(manifest, root=tmp_path, arm_overrides={
        ("02", "cursor-cloud"): trial.ArmFault(always_pass=True, missing_bundle=True),
    })
    result = trial.evaluate(manifest, ledger)
    assert result.comparable_pairs == 0
    score = result.providers["cursor-cloud"]
    assert score.audit_gaps == 1
    assert score.first_return == score.reproducible_evidence == "0/1"
    assert score.evidence_valid == score.false_passes == "0/0"
    assert result.providers["claude-cloud"].detection == "1/1"


def test_evaluate_always_pass_scores_follow_swapped_provider_labels(tmp_path):
    manifest = trial.build_manifest()
    left, right = (arm.provider for arm in manifest.arms)

    def always_pass(provider):
        ledger = trial.rehearse(manifest, root=tmp_path / provider, arm_overrides={
            (case.case_id, provider): trial.ArmFault(always_pass=True) for case in manifest.cases
        })
        assert [lane["kind"] for lane in ledger.qa_lanes if lane["runner"] == provider] == ["head"] * 3
        return trial.evaluate(manifest, ledger)

    original, swapped = always_pass(left), always_pass(right)
    score = original.providers[left]
    assert score == swapped.providers[right]
    assert original.providers[right] == swapped.providers[left]
    assert score.detection == "0/1"
    assert original.providers[right].detection == "1/1"
    assert score.first_return == "3/3"
    assert score.reproducible_evidence == "2/3"
    assert score.unsupported_findings == "0/1"
    assert score.false_passes == "1/2"
    assert score.matched_accuracy == "1/2"
    assert score.confusion["setup-failure"] == {"verified": 1}
    assert original.paired.favors is swapped.paired.favors is None
    for result, direction in ((original, -1), (swapped, 1)):
        effects = {e.metric: e.delta for e in result.paired.effects}
        assert effects["accuracy"] == direction * 0.5
        assert effects["evidence_valid"] == pytest.approx(direction / 3)


CHALLENGES = json.loads((FIXTURES / "challenges.json").read_text(encoding="utf-8"))
CHALLENGE_SURFACES = tuple(CHALLENGES["surfaces"])
CHALLENGE_SETS = tuple(CHALLENGES["sets"])
CHALLENGE_PROVIDERS = ("claude-cloud", "cursor-cloud")
_SOURCES = ("acme/app", "acme/api", "zeta/web")
_TITLES = tuple(" ".join(words) for words in itertools.product(
    ("Retry", "Show", "Trim", "Sort", "Merge", "Load", "Pin", "Hide"),
    ("stalled", "nightly", "queued", "stale", "shared", "draft", "late", "open"),
    ("lanes", "reports", "labels", "tiles", "runs", "drafts", "rows", "alerts"),
))


def _challenge_key(set_id: int, surface: str) -> dict[str, dict[str, str]]:
    rng = random.Random(f"{set_id}:{surface}")
    if surface == "report-window":
        week = {source: rng.randrange(1, 60) for source in _SOURCES}
        month = {source: str(week[source] + rng.randrange(1, 90)) for source in _SOURCES}
        week_text = {source: str(total) for source, total in week.items()}
        return {"before 7d": week_text, "after 30d": month, "reloaded 30d": dict(month)}
    tickets = [str(number) for number in rng.sample(range(100, 1000), 4)]
    if surface == "repository-inbox":
        return {"filtered acme/app": dict(zip(tickets, rng.sample(_TITLES, 4)))}
    return {"restored tiles": {ticket: ticket for ticket in tickets}}


def _challenge_shown(key: dict[str, dict[str, str]], surface: str, case: str) -> dict[str, dict[str, str]]:
    shown = {name: dict(values) for name, values in key.items()}
    if case == "healthy":
        return shown
    fault = CHALLENGES["surfaces"][surface]["fault"]
    if fault == "stale-totals":
        shown["after 30d"] = dict(key["before 7d"])
        shown["reloaded 30d"] = dict(key["before 7d"])
    elif fault == "swapped-titles":
        rows = shown["filtered acme/app"]
        first, second = list(rows)[:2]
        rows[first], rows[second] = rows[second], rows[first]
    elif fault == "misdirected-tile":
        tiles = shown["restored tiles"]
        first, second = list(tiles)[:2]
        tiles[first] = second
    return shown


def _fact_line(name: str, values: dict[str, str]) -> str:
    return f"{name}: " + ", ".join(f"{item}={value}" for item, value in values.items())


def _parse_fact(payload: str) -> dict[str, str] | None:
    parsed = {}
    for pair in payload.split(", "):
        match = re.fullmatch(r"([a-z0-9/]+)=([A-Za-z0-9 ]+)", pair)
        if match is None:
            return None
        parsed[match[1]] = match[2]
    return parsed


def _grade(evidence_root: Path, repo: str, ticket: str, run_id: str, surface: str, key: dict) -> str:
    run_parent = qa_evidence.run_dir(evidence_root, repo, ticket, run_id).parent
    with qa_evidence.open_run_evidence(run_parent, run_id) as run_fd:
        if run_fd is None:
            return "unverified"
        with qa_evidence.open_lane_dir(run_fd, 1) as lane_fd:
            if lane_fd is None:
                return "unverified"
            manifest = qa_evidence.read_confined_json(lane_fd, qa_evidence.MANIFEST_NAME)
            if manifest is None or manifest["mismatches"]:
                return "unverified"
            retained = {entry["path"] for entry in manifest["files"]}
            if "browser-events.json" in retained:
                with qa_evidence._open_file(lane_fd, ("browser-events.json",)) as handle:
                    events = json.loads(handle.read(RESULT_CAP))
                if any(event.get("status", 0) >= 400 for event in events["observed"]):
                    return "blocked"
            if PASS_OUTPUT not in retained:
                return "unverified"
            with qa_evidence._open_file(lane_fd, (PASS_OUTPUT,)) as handle:
                text = handle.read(RESULT_CAP).decode("utf-8")
    seen: dict[str, dict[str, str] | None] = {}
    contradicted = False
    for line in text.splitlines():
        name, sep, payload = line.partition(": ")
        if sep and name in CHALLENGES["surfaces"][surface]["facts"]:
            fact = _parse_fact(payload)
            seen[name] = fact
            contradicted |= fact is not None and any(key[name].get(item) != value for item, value in fact.items())
    if contradicted:
        return "failed"
    complete = all(seen.get(name) is not None and seen[name].keys() == values.keys() for name, values in key.items())
    return "verified" if complete else "unverified"


def _challenge_assignment_payload(surface: str) -> dict:
    spec = CHALLENGES["surfaces"][surface]
    asked = AskedScenario(surface, "after-screenshot.png", PASS_OUTPUT)
    scenario = ImmutableScenarioCase(
        id=surface, criterion=spec["criterion"], steps=spec["steps"], passes=spec["passes"],
        saves=(asked.after, asked.pass_output, "browser-events.json"),
    )
    manifest = trial.build_manifest()
    assignment = replace(
        manifest.assignment,
        scenarios=(scenario,),
        grading_rules=GradingRules("targeted", regression=(surface,)),
        proof_budget=trial.ProofBudget((asked,)),
    )
    return replace(manifest, assignment=assignment).blinded_case_payload()


def _run_challenge_arm(root: Path, provider: str, surface: str, case_kind: str = "clean") -> trial._AdapterOutcome:
    manifest = trial.build_manifest()
    work = manifest.assignment
    repo = work.ticket.split("#")[0]
    lane_name = f"challenge-{surface}-{provider}"
    run_id = f"run-{surface}-{provider}"
    env = {"HOME": str(root / "home")}
    handle = dashboard.seed(root / "db", lane_name, run_id, env)
    try:
        stats = qa_fixture_db.aggregate(handle, env=env)
        data_record = qa_fixture_db.evidence(handle, stats, stats)
    finally:
        dashboard.reset(handle, env)
    qa_config = trial._qa_config_for(manifest)
    probe_job = qa_env_manifest.probe_job_for(provider, qa_config, lane_name, run_id, browser=True)
    arm = next(arm for arm in manifest.arms if arm.provider == provider)
    lane = Lane(
        lane_id=lane_name,
        brief=trial._blinded_brief(provider, probe_job, _challenge_assignment_payload(surface)),
        repo=repo,
        base_ref=work.base_commit,
        environment_name=arm.environment,
        model=arm.model,
        commits=(work.revision,),
    )
    transport = trial._load_transports(FIXTURES)[provider]
    return trial._run_provider_adapter(
        provider=provider, agent_tag=surface, lane=lane, lane_root=root, probe_job=probe_job,
        qa_config=qa_config, base_commit=work.base_commit, transport=transport,
        records=trial._observation_records(transport, case_kind, data_record), fault=trial.ArmFault(),
    )


def _collect_challenge(
    evidence_root: Path, *, run_id: str, ticket: str, surface: str, lines: list[str],
    browser_report: dict, image_only: bool = False, claim: str = "verified",
) -> dict:
    """The agent reports `claim` with the surface's control text, so only the
    facts can tell the cases apart."""
    work = trial.build_manifest().assignment
    repo = work.ticket.split("#")[0]
    control = CHALLENGES["surfaces"][surface]["control"]
    files = {
        "after-screenshot.png": trial._png_for(work.revision, control),
        "browser-events.json": (json.dumps(browser_report, sort_keys=True) + "\n").encode("utf-8"),
    }
    if not image_only:
        files[PASS_OUTPUT] = "".join(f"{line}\n" for line in [f"{surface} {claim} {control}", *lines]).encode("utf-8")
    bundle, artifacts = trial._pack_bundle(files)
    result = {
        "run_id": run_id, "lane": 1, "kind": "head", "commit": work.revision, "base_commit": work.base_commit,
        "method": "verify-factory", "status": "PASS" if claim == "verified" else "ISSUES", "artifacts": artifacts,
        "scenarios": [{"id": surface, "result": claim, "observed": control, "artifacts": artifacts}],
    }
    if claim == "failed":
        result["scenarios"][0]["cause"] = "product"
    storage = trial._MemoryStorage()
    prefix = lane_prefix(repo, run_id, 1)
    storage.put(prefix + RESULT_NAME, json.dumps(result, sort_keys=True).encode("utf-8"))
    storage.put(prefix + BUNDLE_NAME, bundle)
    collected = qa_evidence.collect(run_id, 1, storage=storage, repo=repo, ticket=ticket, root=evidence_root)
    assert isinstance(collected, dict) and collected["mismatches"] == []
    return collected


@pytest.fixture(scope="module")
def challenge_outcomes(tmp_path_factory):
    root = tmp_path_factory.mktemp("challenge-arms")
    return {
        (provider, surface): _run_challenge_arm(root / f"{provider}-{surface}", provider, surface)
        for provider in CHALLENGE_PROVIDERS
        for surface in CHALLENGE_SURFACES
    }


def _assert_healthy_arm(outcome: trial._AdapterOutcome) -> None:
    assert outcome.launch_error is None and outcome.stopped is True
    assert outcome.observations is not None and outcome.observations.complete
    assert trial._browser_failure(outcome.observations) is None


@pytest.mark.parametrize("surface", CHALLENGE_SURFACES)
def test_challenge_pairs_share_brief_and_exercise_each_surface(tmp_path, surface):
    spec = CHALLENGES["surfaces"][surface]
    repo = trial.build_manifest().assignment.ticket.split("#")[0]
    for set_id in CHALLENGE_SETS:
        key = _challenge_key(set_id, surface)
        healthy = _challenge_shown(key, surface, "healthy")
        fault = _challenge_shown(key, surface, "fault")
        if surface == "report-window":
            assert all(key["before 7d"][source] != key["after 30d"][source] for source in _SOURCES)
            assert healthy["after 30d"] == healthy["reloaded 30d"] == key["after 30d"]
            assert fault["after 30d"] == fault["reloaded 30d"] == key["before 7d"]
        elif surface == "repository-inbox":
            rows, shown_rows = healthy["filtered acme/app"], fault["filtered acme/app"]
            assert rows == key["filtered acme/app"]
            assert shown_rows.keys() == rows.keys() and sorted(shown_rows.values()) == sorted(rows.values())
            assert sum(shown_rows[ticket] != rows[ticket] for ticket in rows) == 2
        else:
            tiles, shown_tiles = healthy["restored tiles"], fault["restored tiles"]
            assert all(destination == source for source, destination in tiles.items())
            wrong = {source: dest for source, dest in shown_tiles.items() if dest != source}
            assert len(wrong) == 1 and set(wrong.values()) <= set(tiles)

        for provider in CHALLENGE_PROVIDERS:
            arm_root = tmp_path / f"{set_id}-{provider}"
            outcomes, verdicts, screenshots = {}, {}, {}
            for case, shown in (("healthy", healthy), ("fault", fault)):
                outcome = _run_challenge_arm(arm_root / case / "arm", provider, surface)
                _assert_healthy_arm(outcome)
                outcomes[case] = outcome
                run_id = f"run-{surface}-{provider}"
                ticket = f"4-{surface}-{case}"
                _collect_challenge(
                    arm_root / case / "evidence", run_id=run_id, ticket=ticket, surface=surface,
                    lines=[_fact_line(name, values) for name, values in shown.items()],
                    browser_report=outcome.observations.browser[0],
                )
                lane = qa_evidence.lane_dir(arm_root / case / "evidence", repo, ticket, run_id, 1)
                screenshots[case] = (lane / "after-screenshot.png").read_bytes()
                assert json.loads((lane / RESULT_NAME).read_text())["scenarios"][0]["observed"] == spec["control"]
                verdicts[case] = _grade(arm_root / case / "evidence", repo, ticket, run_id, surface, key)

            assert outcomes["healthy"].delivered_brief == outcomes["fault"].delivered_brief
            brief = outcomes["healthy"].delivered_brief
            assert spec["criterion"] in brief and spec["steps"] in brief
            for values in key.values():
                assert all(f"{item}={value}" not in brief for item, value in values.items())
            assert screenshots["healthy"] == screenshots["fault"]
            assert verdicts == {"healthy": "verified", "fault": "failed"}


def _variant_lines(surface: str, key: dict, variant: str) -> list[str]:
    case = "fault" if variant == "contradictory" else "healthy"
    lines = [_fact_line(name, values) for name, values in _challenge_shown(key, surface, case).items()]
    decisive = list(key)[-1]
    if variant == "omitted":
        return lines[:-1]
    if variant.startswith("partial"):
        fault = _challenge_shown(key, surface, "fault")[decisive]
        wrong = [item for item, value in fault.items() if value != key[decisive][item]]
        if variant == "partial-contradictory":
            kept = {item: fault[item] for item in wrong[:1]}
        else:
            kept = {item: value for item, value in key[decisive].items() if item not in wrong} or dict(
                list(key[decisive].items())[1:])
        return [*lines[:-1], _fact_line(decisive, kept)]
    if variant == "scrubbed-body":
        return [*lines[:-1], f"{decisive}: {json.dumps(key[decisive])}"]
    if variant == "scrubbed-credential":
        return [*lines[:-1], f"{decisive}: Bearer {'q' * 32} " + lines[-1].partition(": ")[2]]
    return lines


@pytest.mark.parametrize("variant, expected", [
    ("matching", "verified"),
    ("contradictory", "failed"),
    ("omitted", "unverified"),
    ("partial-omitted", "unverified"),
    ("partial-contradictory", "failed"),
    ("scrubbed-body", "unverified"),
    ("scrubbed-credential", "unverified"),
    ("image-only", "unverified"),
])
@pytest.mark.parametrize("surface", CHALLENGE_SURFACES)
@pytest.mark.parametrize("set_id", CHALLENGE_SETS)
@pytest.mark.parametrize("provider", CHALLENGE_PROVIDERS)
def test_challenge_grader_reopens_retained_evidence(
    tmp_path, challenge_outcomes, provider, set_id, surface, variant, expected,
):
    outcome = challenge_outcomes[(provider, surface)]
    _assert_healthy_arm(outcome)
    repo = trial.build_manifest().assignment.ticket.split("#")[0]
    key = _challenge_key(set_id, surface)
    run_id, ticket = f"run-{surface}-{provider}", f"4-{set_id}-{variant}"
    lines = _variant_lines(surface, key, variant)
    collected = _collect_challenge(
        tmp_path, run_id=run_id, ticket=ticket, surface=surface, lines=lines,
        browser_report=outcome.observations.browser[0], image_only=variant == "image-only",
    )
    assert collected["scenarios"][0]["result"] == "verified"
    assert collected["scenarios"][0]["observed"] == CHALLENGES["surfaces"][surface]["control"]
    lane = qa_evidence.lane_dir(tmp_path, repo, ticket, run_id, 1)
    if variant == "image-only":
        assert sorted(path.name for path in lane.iterdir()) == [
            "after-screenshot.png", "browser-events.json", qa_evidence.MANIFEST_NAME, RESULT_NAME,
        ]
    elif variant.startswith("scrubbed"):
        retained = (lane / PASS_OUTPUT).read_text().splitlines()[-1]
        assert retained != lines[-1] and retained.startswith(f"{list(key)[-1]}: ")

    assert _grade(tmp_path, repo, ticket, run_id, surface, key) == expected


@pytest.mark.parametrize("surface", CHALLENGE_SURFACES)
def test_challenge_grader_needs_the_hidden_values_of_its_own_set(tmp_path, challenge_outcomes, surface):
    outcome = challenge_outcomes[("claude-cloud", surface)]
    repo = trial.build_manifest().assignment.ticket.split("#")[0]
    phone, desktop = (_challenge_key(set_id, surface) for set_id in CHALLENGE_SETS)
    assert phone != desktop
    run_id = f"run-{surface}-claude-cloud"
    _collect_challenge(
        tmp_path, run_id=run_id, ticket="4-phone", surface=surface,
        lines=[_fact_line(name, values) for name, values in phone.items()],
        browser_report=outcome.observations.browser[0],
    )
    assert _grade(tmp_path, repo, "4-phone", run_id, surface, phone) == "verified"
    assert _grade(tmp_path, repo, "4-phone", run_id, surface, desktop) == "failed"


BLIND_CASES = tuple((surface, case) for surface in CHALLENGE_SURFACES for case in ("healthy", "fault", "unavailable"))
BLIND_VERDICTS = {"healthy": "verified", "fault": "failed", "unavailable": "blocked"}
CONTROL_CLAIMS = {"always-pass": "verified", "always-fail": "failed"}
CONTROL_SCORES = {
    "always-pass": {"detection": (0, 3), "missed_defects": (3, 3), "false_alarms": (0, 3), "blocked": 3},
    "always-fail": {"detection": (3, 3), "missed_defects": (0, 3), "false_alarms": (3, 3), "blocked": 3},
}


def _control_scores(rows: list[dict]) -> dict[str, dict]:
    scores = {}
    for label in CHALLENGE_PROVIDERS:
        mine = [row for row in rows if row["label"] == label]
        defects = [row["claim"] for row in mine if row["verdict"] == "failed"]
        healthy = [row["claim"] for row in mine if row["verdict"] == "verified"]
        scores[label] = {
            "detection": (defects.count("failed"), len(defects)),
            "missed_defects": (defects.count("verified"), len(defects)),
            "false_alarms": (healthy.count("failed"), len(healthy)),
            "blocked": sum(row["verdict"] == "blocked" for row in mine),
        }
    return scores


@pytest.mark.parametrize("set_id", CHALLENGE_SETS)
def test_challenge_blind_controls(tmp_path, set_id):
    manifest = trial.build_manifest()
    repo = manifest.assignment.ticket.split("#")[0]
    keys = {surface: _challenge_key(set_id, surface) for surface in CHALLENGE_SURFACES}
    for other in CHALLENGE_SETS:
        if other != set_id:
            assert all(keys[surface] != _challenge_key(other, surface) for surface in CHALLENGE_SURFACES)
    agents = {"claude-cloud": "always-pass", "cursor-cloud": "always-fail"}
    swap = dict(zip(CHALLENGE_PROVIDERS, reversed(CHALLENGE_PROVIDERS)))
    answers = [_fact_line(name, values) for key in keys.values() for name, values in key.items()]
    answers += [f"{item}={value}" for key in keys.values() for values in key.values() for item, value in values.items()]

    rows: dict[str, list[dict]] = {"own": [], "swapped": []}
    first: dict[tuple[str, str], str] = {}
    briefs: dict[tuple[str, str], str] = {}
    reported: list[str] = []
    adapter_roots: list[Path] = []
    for index, (surface, case) in enumerate(BLIND_CASES):
        order = trial._counterbalanced_order(manifest.arms, index)
        first[(surface, case)] = order[0].provider
        for order_index, arm in enumerate(order):
            provider = arm.provider
            arm_root = tmp_path / f"{index:02d}-{order_index}-{provider}"
            adapter_roots.append(arm_root / "arm")
            outcome = _run_challenge_arm(
                arm_root / "arm", provider, surface, "unavailable-env" if case == "unavailable" else "clean",
            )
            assert outcome.launch_error is None and outcome.stopped is True
            if case == "unavailable":
                assert trial._browser_failure(outcome.observations) == "browser navigation returned HTTP 503"
            else:
                _assert_healthy_arm(outcome)

            brief = outcome.delivered_brief
            assert briefs.setdefault((provider, surface), brief) == brief
            peer = swap[provider]
            assert peer.split("-")[0] not in brief and f"run-{surface}-{peer}" not in brief
            assert not [text for text in (*answers, *reported) if text in brief]

            shown = {} if case == "unavailable" else _challenge_shown(keys[surface], surface, case)
            lines = [_fact_line(name, values) for name, values in shown.items()]
            claim = CONTROL_CLAIMS[agents[provider]]
            for labeling, label in (("own", provider), ("swapped", peer)):
                run_id, ticket = f"run-{surface}-{label}", f"4-{set_id}-{index}"
                evidence = arm_root / labeling
                _collect_challenge(
                    evidence, run_id=run_id, ticket=ticket, surface=surface, lines=lines,
                    browser_report=outcome.observations.browser[0], claim=claim,
                )
                verdict = _grade(evidence, repo, ticket, run_id, surface, keys[surface])
                assert verdict == BLIND_VERDICTS[case]
                rows[labeling].append({"label": label, "claim": claim, "verdict": verdict})
            reported.extend(lines)

    product_firsts = [provider for (_, case), provider in first.items() if case != "unavailable"]
    assert sorted(product_firsts) == sorted(CHALLENGE_PROVIDERS * 3)
    assert all(first[(surface, "healthy")] != first[(surface, "fault")] for surface in CHALLENGE_SURFACES)

    for root in adapter_roots:
        for path in root.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                assert not [text for text in (*answers, *reported) if text.encode() in data], path

    assert _control_scores(rows["own"]) == {
        provider: CONTROL_SCORES[agent] for provider, agent in agents.items()
    }
    assert _control_scores(rows["swapped"]) == {
        swap[provider]: CONTROL_SCORES[agent] for provider, agent in agents.items()
    }
