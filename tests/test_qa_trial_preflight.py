import ast
import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from lib.redact import redact
from scripts import qa_trial_preflight as preflight
from tests.test_qa_trial_readiness import CLAUDE, CURSOR, FIXTURE_NOW, PROVIDERS, live_receipt


@pytest.fixture
def env(tmp_path):
    return {"HOME": str(tmp_path / "home"), "ORCH_STATE_DIR": str(tmp_path / "production")}


@pytest.fixture
def evidence(tmp_path):
    receipts = {}
    for provider in PROVIDERS:
        arm = asdict(live_receipt(provider))
        for name in ("workspace_root", "datastore_root", "evidence_root"):
            arm["paths"][name] = str(tmp_path / provider / name)
        receipts[provider] = arm
    digest = (Path(__file__).parent / "fixtures/qa_provider_trial/manifest.sha256").read_text().strip()
    target = {"revision": receipts[CLAUDE]["revision"], "manifest_digest": digest}
    return json.loads(json.dumps({
        "receipts": receipts,
        "target": target,
        "opt_in": {**target, "enabled": True},
        "approval": {**target, "approved": True, "provider_caps": {CLAUDE: 1, CURSOR: 1}, "total_cap": 2},
        "meter": {"available": True, "trustworthy": True},
        "stop_capability": {"confirmed_providers": list(PROVIDERS)},
    }))


@pytest.mark.parametrize("empty", [None, {}])
def test_no_evidence_is_no_go_with_every_input_unknown(empty, env):
    result = preflight.assess(empty, now=FIXTURE_NOW, env=env)
    assert result.decision == "no-go"
    assert result.input_unknowns == preflight.INPUT_UNKNOWNS == (
        "evidence", "receipt:claude-cloud", "receipt:cursor-cloud", "target", "opt-in", "approval", "meter",
        "stop-capability",
    )
    assert result.residual_unknowns == preflight.RESIDUAL_UNKNOWNS == (
        "measured-spend", "hosted-stop-confirmation", "hosted-capability", "meter-reading-live", "case-bundle-provenance",
    )
    assert result.launch_authority == "none"


def test_eligible_evidence_is_go_without_authority(evidence, env):
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.decision == "go"
    assert result.reasons == result.preflight_reasons == result.input_unknowns == ()
    assert result.residual_unknowns == preflight.RESIDUAL_UNKNOWNS
    out = preflight.render_assessment(result)
    assert out == redact(out) == json.dumps(json.loads(out), sort_keys=True, separators=(",", ":"))
    assert json.loads(out)["launch_permission"] == result.launch_authority == "none"
    assert result.readiness["live_qualified"] is True
    assert result.readiness["pair_enabled"] is result.readiness["launch_allowed"] is False
    assert result.readiness["revision"].replace(":", "") == evidence["target"]["revision"]
    assert evidence["target"]["revision"] not in out


@pytest.mark.parametrize(("name", "change", "reason"), [
    ("target", None, "target-invalid"),
    ("opt_in", None, "opt-in-missing"),
    ("opt_in", {"enabled": False}, "opt-in-disabled"),
    ("opt_in", {"enabled": "true"}, "opt-in-disabled"),
    ("opt_in", {"revision": "e" * 40}, "opt-in-target-mismatch"),
    ("approval", None, "approval-missing"),
    ("approval", {"approved": False}, "approval-not-granted"),
    ("approval", {"approved": "true"}, "approval-not-granted"),
    ("approval", {"total_cap": 0}, "total-cap-invalid"),
    ("approval", {"manifest_digest": "e" * 64}, "approval-target-mismatch"),
    ("meter", None, "meter-missing"),
    ("meter", {"available": False}, "meter-unavailable"),
    ("meter", {"trustworthy": False}, "meter-untrustworthy"),
    ("stop_capability", None, "stop-capability-missing"),
    ("stop_capability", {"confirmed_providers": [CLAUDE]}, "stop-capability-unconfirmed"),
])
def test_missing_or_refused_decision_is_no_go(evidence, env, name, change, reason):
    if change is None:
        del evidence[name]
    else:
        evidence[name].update(change)
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.decision == "no-go"
    assert result.input_unknowns == ((name.replace("_", "-"),) if change is None else ())
    assert result.preflight_reasons == (reason,)
    assert json.loads(preflight.render_assessment(result))["preflight_reasons"] == [reason]


@pytest.mark.parametrize("reason", ["manifest-digest-not-frozen", "control-not-frozen-clean", "receipt-revision-mismatch"])
def test_unfrozen_binding_is_no_go(evidence, env, reason):
    if reason == "manifest-digest-not-frozen":
        for key in ("target", "opt_in", "approval"):
            evidence[key]["manifest_digest"] = "e" * 64
    else:
        for arm in evidence["receipts"].values():
            if reason == "control-not-frozen-clean":
                arm["control"]["control_id"] = "seeded-defect"
            else:
                arm["revision"] = "e" * 40
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.readiness["capable"] and not result.preflight_reasons
    assert result.decision == "no-go" and result.reasons == (reason,)


def test_live_receipts_required(evidence, env):
    del evidence["receipts"][CLAUDE]
    evidence["receipts"][CURSOR]["origin"] = "fixture"
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.input_unknowns == ("receipt:claude-cloud",)
    assert result.decision == "no-go"
    assert {r["code"] for r in result.readiness["refusals"]} == {"missing_field", "simulated_or_unknown_receipt"}


@pytest.mark.parametrize(("patch", "field"), [
    (["private-value"], "evidence"),
    ({"private-value": True}, "evidence"),
    ({"receipts": "private-value"}, "receipts"),
    ({"approval": {"private-value": True}}, "approval"),
    ({"target": {"manifest_digest": ["private-value"], "revision": "b" * 40}}, "target"),
    ({"stop_capability": {"confirmed_providers": [*PROVIDERS, ["private-value"]]}}, "stop_capability"),
])
def test_malformed_evidence_is_no_go_without_echo(evidence, env, patch, field):
    data = evidence | patch if isinstance(patch, dict) else patch
    result = preflight.assess(data, now=FIXTURE_NOW, env=env)
    assert result.decision == "no-go"
    assert f"evidence-invalid:{field}" in result.reasons
    assert "private-value" not in preflight.render_assessment(result)


def test_incomplete_receipt_limits_cannot_inherit_defaults(evidence, env):
    evidence["receipts"][CLAUDE]["limits"] = {}
    assert preflight.assess(evidence, now=FIXTURE_NOW, env=env).decision == "no-go"


def test_unknown_provider_does_not_hide_present_receipts(evidence, env):
    evidence["receipts"]["private-value"] = {}
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.decision == "no-go" and result.input_unknowns == ()
    assert result.reasons == ("evidence-invalid:receipts",)
    assert "private-value" not in preflight.render_assessment(result)


def test_missing_frozen_manifest_is_no_go(evidence, env, monkeypatch, tmp_path):
    monkeypatch.setattr(preflight, "_MANIFEST", tmp_path / "absent")
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.decision == "no-go" and result.reasons == ("manifest-digest-not-frozen",)


def test_assessment_is_redacted(evidence, env):
    token = "ghp_" + "x" * 32
    for arm in evidence["receipts"].values():
        arm["boot"]["commands"] = [token, "/home/private/run"]
    evidence["receipts"][CURSOR]["paths"]["evidence_root"] = env["ORCH_STATE_DIR"]
    result = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert result.decision == "no-go"
    assert [r["code"] for r in result.readiness["refusals"]] == ["production_destination"]
    out = preflight.render_assessment(result)
    for private in (token, "/home/private/run", env["ORCH_STATE_DIR"], "a" * 40):
        assert private not in out
        with pytest.raises(ValueError, match="unsafe"):
            preflight.render_assessment(replace(result, reasons=(private,)))


def test_assess_makes_no_external_call(evidence, env, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("external call from offline assessment")

    for operation in (
        "socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen", "urllib.request.urlopen",
        "sqlite3.connect", "lib.qa_trial_limits.TrialLedger.__init__",
    ):
        monkeypatch.setattr(operation, forbidden)
    for data, decision in ((None, "no-go"), (evidence, "go")):
        result = preflight.assess(data, now=FIXTURE_NOW, env=env)
        assert json.loads(preflight.render_assessment(result))["decision"] == decision


def test_assess_never_constructs_operator_decisions():
    tree = ast.parse(Path(preflight.__file__).read_text())
    loader = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_load_evidence")
    decisions = {"OperatorOptIn", "BudgetApproval", "MeterObservation", "StopCapability"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node).split(".")[-1] in decisions:
            assert node in ast.walk(loader)
        if isinstance(node, ast.keyword) and node.arg in {"enabled", "approved"}:
            assert not (isinstance(node.value, ast.Constant) and node.value.value is True)
