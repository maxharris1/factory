import ast
import itertools
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from lib import qa_trial_readiness as readiness
from lib.qa_trial_limits import MAX_RESULT_BYTES, MeterObservation, MeterProbe, ReservationStatus, TrialLedger
from lib.redact import redact
from scripts import qa_trial_preflight as preflight
from tests.test_qa_trial_limits import FakeLauncher
from tests.test_qa_trial_readiness import AUTHORITY_FIELDS, CLAUDE, CURSOR, FIXTURE_NOW, PROVIDERS, live_receipt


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


RETURNED = preflight.ArmObservation("returned", 0, 0)
RUNNING = preflight.ArmObservation("running", 0, 0)
NO_FAULTS = dict.fromkeys(("failed_start", "refused", "bad_evidence", "timeout", "collection_fault", "missing_data"), 0)
UNKNOWN_TIMING = dict.fromkeys(PROVIDERS, "unknown")


class FakeArms:
    def __init__(self):
        self.launch = Mock(side_effect=lambda provider, cost, payload: f"private-arm-{provider}")
        self.request_stop = Mock()
        self.confirm_stopped = Mock(return_value=True)
        self.script = {}

    def observe(self, provider, arm_id):
        assert arm_id == f"private-arm-{provider}"
        step = next(self.script.get(provider, iter(())), RETURNED)
        if isinstance(step, Exception):
            raise step
        return step


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def launch_args(tmp_path, env):
    meter = Mock(spec=MeterProbe)
    meter.observe.return_value = MeterObservation(available=True, trustworthy=True)
    operator = Mock(spec=preflight.OperatorControl)
    operator.stop_requested.return_value = False
    clock = FakeClock()
    return dict(
        now=FIXTURE_NOW, env=env, launcher=FakeArms(), operator=operator, meter_probe=meter,
        ledger_dir=tmp_path / "ledger", clock=clock, sleep=clock.sleep,
    )


def _prepare(evidence, env, launch_args, **kwargs):
    return preflight.prepare(evidence, now=FIXTURE_NOW, env=env, ledger_dir=launch_args["ledger_dir"], **kwargs)


@pytest.mark.parametrize(("cursor_cap", "total_cap", "reason"), [
    (1, 1.5, "total-cap-exceeded"),
    (1, 1, "total-cap-exceeded"),
    (1e-30, 1, "total-cap-exceeded"),
    (1e-100, 2, "amount-invalid"),
])
def test_pair_budget_refused_before_either_launch(evidence, env, launch_args, cursor_cap, total_cap, reason):
    payload = _prepare(evidence, env, launch_args).payload
    evidence["approval"]["provider_caps"][CURSOR] = cursor_cap
    evidence["approval"]["total_cap"] = total_cap

    # Model a matching binding issued before the pair budget check existed.
    binding = preflight._binding(evidence, (), payload, launch_args["ledger_dir"])
    prepared = preflight.PreparedCanary(payload, binding)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.attempted == ()
    assert result.refused == (reason,)
    assert result.timing == UNKNOWN_TIMING and result.faults == NO_FAULTS
    assert result.dispositions == {p: preflight.ArmDisposition("not_launched", (reason,)) for p in PROVIDERS}
    assert result.ledger is None and result.launch_authority == "none"
    launch_args["launcher"].launch.assert_not_called()
    launch_args["meter_probe"].observe.assert_not_called()
    assert not launch_args["ledger_dir"].exists()

    assessment = preflight.assess(evidence, now=FIXTURE_NOW, env=env)
    assert assessment.decision == "no-go" and assessment.reasons == (reason,)
    with pytest.raises(ValueError, match=reason):
        _prepare(evidence, env, launch_args)


@pytest.mark.parametrize("total_cap", [1.5, 2])
def test_eligible_pair_gets_identical_blinded_work_once_per_arm(evidence, env, launch_args, tmp_path, total_cap):
    evidence["approval"]["provider_caps"][CURSOR] = 0.5
    evidence["approval"]["total_cap"] = total_cap
    prepared = _prepare(evidence, env, launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)

    assert result.attempted == (CLAUDE, CURSOR)
    assert result.dispositions == {p: preflight.ArmDisposition("returned") for p in PROVIDERS}
    assert result.refused == ()
    assert result.faults == NO_FAULTS
    assert result.ledger["stopped"] is False and result.ledger["attempts"]["total"] == "2/2"
    launch_args["launcher"].request_stop.assert_not_called()
    assert "private-arm" not in repr(result)
    calls = launch_args["launcher"].launch.call_args_list
    assert calls == [call(CLAUDE, Decimal(1), prepared.payload), call(CURSOR, Decimal("0.5"), prepared.payload)]
    assert launch_args["meter_probe"].observe.call_count == 2
    for invocation in calls:
        payload = invocation.args[2]
        assert readiness.assert_blinded_payload(payload, forbidden_values=(*PROVIDERS, str(tmp_path))) == payload
        assert payload["control"]["control_id"] == "clean-dashboard"
    snapshot = TrialLedger(launch_args["ledger_dir"]).snapshot()
    assert snapshot.provider_attempts == {CLAUDE: 1, CURSOR: 1}
    assert snapshot.total_attempts == 2


def test_launch_order_matches_frozen_clean_case(evidence, env, launch_args):
    from scripts.qa_provider_trial import _counterbalanced_order, build_manifest

    manifest = build_manifest()
    assert (manifest.cases[0].case_id, manifest.cases[0].kind) == ("01", "clean")
    prepared = _prepare(evidence, env, launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.attempted == tuple(arm.provider for arm in _counterbalanced_order(manifest.arms, 0))


@pytest.mark.parametrize("root", ["workspace_root", "datastore_root", "evidence_root"])
def test_shared_roots_block_launch(evidence, env, launch_args, root):
    prepared = _prepare(evidence, env, launch_args)
    arms = evidence["receipts"]
    arms[CURSOR]["paths"][root] = arms[CLAUDE]["paths"][root]
    with pytest.raises(ValueError, match="readiness-not-qualified"):
        _prepare(evidence, env, launch_args)
    assert preflight.launch_pair(prepared, evidence, **launch_args).refused == ("binding-replaced",)
    launch_args["launcher"].launch.assert_not_called()
    assert not launch_args["ledger_dir"].exists()


@pytest.mark.parametrize("change", ["stale", "aliased"])
def test_launch_rechecks_readiness_before_reserving(evidence, env, launch_args, change):
    prepared = _prepare(evidence, env, launch_args)
    if change == "stale":
        launch_args["now"] += readiness.DEFAULT_MAX_AGE_SECONDS
    else:
        left, right = (Path(evidence["receipts"][p]["paths"]["workspace_root"]) for p in PROVIDERS)
        left.mkdir(parents=True)
        right.parent.mkdir()
        right.symlink_to(left, target_is_directory=True)
    assert preflight.launch_pair(prepared, evidence, **launch_args).refused == ("readiness-not-qualified",)
    launch_args["launcher"].launch.assert_not_called()
    assert not launch_args["ledger_dir"].exists()


@pytest.mark.parametrize("location", ["production", "workspace_root", "datastore_root", "evidence_root"])
def test_private_ledger_stays_outside_production_and_arms(evidence, env, launch_args, location):
    paths = evidence["receipts"][CLAUDE]["paths"]
    root = Path(env["ORCH_STATE_DIR"] if location == "production" else paths[location])
    root.mkdir(parents=True)
    launch_args["ledger_dir"] = root / "ledger"
    prepared = _prepare(evidence, env, launch_args)
    assert preflight.launch_pair(prepared, evidence, **launch_args).refused == ("ledger-not-isolated",)
    launch_args["launcher"].launch.assert_not_called()
    assert not launch_args["ledger_dir"].exists()


def test_prepare_refuses_forbidden_content(evidence, env, launch_args):
    with pytest.raises(ValueError, match="payload breaks grader blinding"):
        _prepare(evidence, env, launch_args, forbidden_values=("clean-dashboard",))


def test_failed_start_is_not_retried_or_replaced(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    launch_args["launcher"].launch.side_effect = RuntimeError("private")
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    launch_args["launcher"].launch.assert_called_once_with(CLAUDE, Decimal(1), prepared.payload)
    assert result.attempted == (CLAUDE,)
    assert result.dispositions == {
        CLAUDE: preflight.ArmDisposition("failed_start", ("launch-failed",)),
        CURSOR: preflight.ArmDisposition("not_launched", ("pair-stopped",)),
    }
    snapshot = TrialLedger(launch_args["ledger_dir"]).snapshot()
    assert snapshot.total_attempts == 1 and snapshot.stopped


def test_replayed_synthetic_success_cannot_launch_or_count(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    launch_args["launcher"].launch.side_effect = RuntimeError()
    failed = preflight.launch_pair(prepared, evidence, **launch_args)
    assert failed.faults == NO_FAULTS | {"failed_start": 1}
    launch_args["launcher"] = FakeArms()
    replay = preflight.launch_pair(prepared, evidence, **launch_args)
    launch_args["launcher"].launch.assert_not_called()
    assert replay.dispositions[CLAUDE].reasons == ("trial-stopped",)
    assert {d.outcome for d in replay.dispositions.values()} == {"not_launched"}
    assert replay.faults == NO_FAULTS and replay.timing == UNKNOWN_TIMING
    assert replay.ledger["attempts"] == failed.ledger["attempts"]
    assert replay.ledger["attempts"]["failed_starts"] == 1


def test_meter_refusal_before_second_arm_consumes_no_attempt(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    launch_args["meter_probe"].observe.side_effect = [MeterObservation(True, True), MeterObservation(True, False)]
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.attempted == (CLAUDE,)
    assert result.dispositions == {
        CLAUDE: preflight.ArmDisposition("returned", (), stop_confirmed=True),
        CURSOR: preflight.ArmDisposition("not_launched", ("preflight-not-allowed",)),
    }
    assert result.ledger["stopped"] is True and result.ledger["escalation_required"] is False
    launch_args["launcher"].launch.assert_called_once()
    assert TrialLedger(launch_args["ledger_dir"]).snapshot().total_attempts == 1


def test_relaunch_on_same_ledger_adds_no_attempt(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    clean = preflight.launch_pair(prepared, evidence, **launch_args)
    assert clean.dispositions == {p: preflight.ArmDisposition("returned") for p in PROVIDERS}
    arms = launch_args["launcher"]
    arms.observe = Mock(return_value=RETURNED)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.attempted == ()
    assert "provider-limit-reached" in result.dispositions[CLAUDE].reasons
    assert arms.launch.call_count == 2
    arms.observe.assert_not_called()
    assert TrialLedger(launch_args["ledger_dir"]).snapshot().total_attempts == 2
    assert {p: d.outcome for p, d in result.dispositions.items()} == dict.fromkeys(PROVIDERS, "not_launched")
    assert result.faults == NO_FAULTS and result.timing == UNKNOWN_TIMING


def test_replay_against_fresh_ledger_is_binding_replaced(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    assert preflight.launch_pair(prepared, evidence, **launch_args).attempted == PROVIDERS
    launch_args["ledger_dir"] = launch_args["ledger_dir"].with_name("fresh")
    launch_args["launcher"] = FakeArms()
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.refused == ("binding-replaced",)
    assert result.attempted == ()
    assert result.dispositions == {p: preflight.ArmDisposition("not_launched", result.refused) for p in PROVIDERS}
    assert result.faults == NO_FAULTS and result.timing == UNKNOWN_TIMING
    launch_args["launcher"].launch.assert_not_called()
    assert not launch_args["ledger_dir"].exists()


def test_single_clean_pair_cannot_change_routing_verdict(evidence, env, launch_args):
    from tests.test_qa_provider_eval import _paired, _pairs

    def keys(value):
        if isinstance(value, dict):
            yield from value
            value = value.values()
        elif not isinstance(value, (tuple, list)):
            return
        for item in value:
            yield from keys(item)

    prepared = _prepare(evidence, env, launch_args)
    clean = preflight.launch_pair(prepared, evidence, **launch_args)
    replay = preflight.launch_pair(prepared, evidence, **launch_args)
    assert clean.attempted == PROVIDERS and not replay.attempted
    for result in (clean, replay):
        assert result.launch_authority == "none"
        assert {"routing_verdict", "verdict", "favors", "gate_effect"}.isdisjoint(keys(asdict(result)))
    decision = _paired(_pairs(1, evidence_valid=True))
    assert decision.verdict == "inconclusive" and decision.favors is None


@pytest.mark.parametrize("field", [
    *PROVIDERS, "target", "opt_in", "approval", "meter", "stop_capability", "forbidden_values", "payload",
    "ledger_dir", "redirected-parent",
])
def test_binding_replaced_after_preflight_blocks_launch(evidence, env, launch_args, monkeypatch, field):
    if field == "redirected-parent":
        parent = launch_args["ledger_dir"].with_name("parent")
        launch_args["ledger_dir"] = parent / "ledger"
    prepared = _prepare(evidence, env, launch_args)
    if field in PROVIDERS:
        evidence["receipts"][field]["recorded_at"] -= 1
    elif field == "forbidden_values":
        launch_args[field] = ("private",)
    elif field == "payload":
        prepared.payload["doctor"].append("extra")
    elif field == "redirected-parent":
        parent.symlink_to(parent.parent, target_is_directory=True)
    elif field == "ledger_dir":
        launch_args[field] = launch_args[field].with_name("other")
    else:
        evidence[field].update({
            "target": {"revision": "e" * 40},
            "opt_in": {"enabled": False},
            "approval": {"total_cap": 3},
            "meter": {"trustworthy": False},
            "stop_capability": {"confirmed_providers": [CURSOR, CLAUDE]},
        }[field])
    monkeypatch.setattr(TrialLedger, "__init__", Mock(side_effect=AssertionError("opened ledger")))
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.refused == ("binding-replaced",)
    assert result.attempted == ()
    launch_args["launcher"].launch.assert_not_called()


def test_first_launcher_cannot_change_second_assignment(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    expected = json.dumps(prepared.payload, sort_keys=True)

    def launch(provider, cost, payload):
        if provider == CLAUDE:
            evidence.clear()
            payload["boot"].clear()
            prepared.payload["reset"].clear()
        return "private-arm-" + provider

    launch_args["launcher"].launch.side_effect = launch
    assert preflight.launch_pair(prepared, evidence, **launch_args).attempted == PROVIDERS
    assert json.dumps(launch_args["launcher"].launch.call_args.args[2], sort_keys=True) == expected


def _remaining_authority(evidence, ledger_dir):
    _, auth, _, _ = preflight._load_evidence(evidence)
    ledger = TrialLedger(ledger_dir)
    return {p: ledger.reserve(auth, provider=p, worst_case_cost=1).reasons for p in PROVIDERS}


def _stop_on_launch(launch_args, target, answer=True):
    def launch(provider, cost, payload):
        if provider == target:
            launch_args["operator"].stop_requested.side_effect = [answer]
        return f"private-arm-{provider}"

    launch_args["launcher"].launch.side_effect = launch


def _stop_during_second_arm(launch_args):
    _stop_on_launch(launch_args, CURSOR)
    launch_args["launcher"].script[CURSOR] = itertools.repeat(RUNNING)


def _scripted(observations):
    return lambda launch_args: launch_args["launcher"].script.update(
        {provider: iter(steps) for provider, steps in observations.items()}
    )


def _forever_running(provider):
    return lambda launch_args: launch_args["launcher"].script.update({provider: itertools.repeat(RUNNING)})


@pytest.mark.parametrize(("fault", "inject"), [
    ("failed_start", lambda args: setattr(args["launcher"].launch, "side_effect", RuntimeError())),
    ("refused", _scripted({CLAUDE: [preflight.ArmObservation("refused", 0, 0)]})),
    ("bad_evidence", _scripted({CURSOR: [preflight.ArmObservation("bad_evidence", 0, 0)]})),
    ("timeout", _forever_running(CLAUDE)),
    ("collection_fault", _scripted({CLAUDE: [RuntimeError()]})),
    ("missing_data", _scripted({CLAUDE: [preflight.ArmObservation("returned")]})),
])
def test_fault_classes_are_counted_separately(evidence, env, launch_args, fault, inject):
    prepared = _prepare(evidence, env, launch_args)
    inject(launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.faults == NO_FAULTS | {fault: 1}
    if fault in {"failed_start", "collection_fault"}:
        assert result.timing == UNKNOWN_TIMING
    elif fault == "timeout":
        assert result.timing == {CLAUDE: 1830.0, CURSOR: "unknown"}


@pytest.mark.parametrize(("observation", "field"), [
    (preflight.ArmObservation("returned", bundle_bytes=0), "result_bytes"),
    (preflight.ArmObservation("running", result_bytes=0), "bundle_bytes"),
])
def test_missing_size_is_unknown_never_zero(evidence, env, launch_args, observation, field):
    prepared = _prepare(evidence, env, launch_args)
    _scripted({CLAUDE: [observation]})(launch_args)
    with patch.object(
        TrialLedger, "observe_arm_limits", autospec=True, side_effect=TrialLedger.observe_arm_limits,
    ) as limits:
        result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.dispositions[CLAUDE] == preflight.ArmDisposition(
        "missing_data", (f"observation-missing:{field}",), True,
    )
    assert result.ledger["stop_reasons"] == ["operator_cancelled"]
    assert result.attempted == (CLAUDE,)
    limits.assert_not_called()


@pytest.mark.parametrize(("elapsed", "observation", "outcome", "stop"), [
    (1800, preflight.ArmObservation("running"), "missing_data", "operator_cancelled"),
    (1830, preflight.ArmObservation("running"), "timeout", "timeout_exceeded"),
    (1830, preflight.ArmObservation("returned", result_bytes=0), "timeout", "timeout_exceeded"),
    (1830, preflight.ArmObservation("refused"), "timeout", "timeout_exceeded"),
])
def test_missing_sizes_at_timeout_boundary(evidence, env, launch_args, elapsed, observation, outcome, stop):
    prepared = _prepare(evidence, env, launch_args)
    polls = elapsed // preflight.POLL_SECONDS
    _scripted({CLAUDE: [RUNNING] * polls + [observation]})(launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.ledger["stop_reasons"] == [stop]
    assert result.faults == NO_FAULTS | {outcome: 1}
    assert result.timing == {CLAUDE: elapsed, CURSOR: "unknown"}
    assert result.dispositions[CLAUDE].stop_confirmed is True
    if outcome == "timeout":
        assert result.dispositions[CLAUDE].reasons == (stop,)


@pytest.mark.parametrize(("steps", "timing"), [
    ({CLAUDE: [RUNNING], CURSOR: [RUNNING, RUNNING]}, {CLAUDE: 30.0, CURSOR: 60.0}),
    ({CLAUDE: [preflight.ArmObservation("refused", 0, 0)]}, {CLAUDE: 0.0, CURSOR: "unknown"}),
    ({CLAUDE: [RUNNING, RUNNING, RuntimeError()]}, {CLAUDE: 30.0, CURSOR: "unknown"}),
])
def test_timing_is_kept_per_arm_and_unknown_when_unobserved(evidence, env, launch_args, steps, timing):
    prepared = _prepare(evidence, env, launch_args)
    _scripted(steps)(launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.timing == timing


def _disposition(outcome, reason=None):
    if outcome in ("not_launched", "failed_start"):
        return preflight.ArmDisposition(outcome, (reason,))
    return preflight.ArmDisposition(outcome, (reason,) if reason else (), stop_confirmed=True)


@pytest.mark.parametrize(("inject", "claude", "cursor", "stop_reasons"), [
    pytest.param(
        _scripted({CLAUDE: [preflight.ArmObservation("refused")]}),
        ("refused", "operator_cancelled"), ("not_launched", "pair-stopped"), ["operator_cancelled"],
        id="first-arm-refusal",
    ),
    pytest.param(
        _scripted({CLAUDE: [RUNNING, preflight.ArmObservation("bad_evidence")]}),
        ("bad_evidence", "operator_cancelled"), ("not_launched", "pair-stopped"), ["operator_cancelled"],
        id="first-arm-bad-evidence",
    ),
    pytest.param(
        _scripted({CURSOR: [preflight.ArmObservation("bad_evidence")]}),
        ("returned", None), ("bad_evidence", "operator_cancelled"), ["operator_cancelled"],
        id="second-arm-bad-evidence",
    ),
    pytest.param(
        _forever_running(CLAUDE),
        ("timeout", "timeout_exceeded"), ("not_launched", "pair-stopped"), ["timeout_exceeded"],
        id="first-arm-timeout",
    ),
    pytest.param(
        _forever_running(CURSOR),
        ("returned", None), ("timeout", "timeout_exceeded"), ["timeout_exceeded"],
        id="second-arm-timeout",
    ),
    pytest.param(
        _stop_during_second_arm,
        ("returned", None), ("stopped", "operator_cancelled"), ["operator_cancelled"],
        id="operator-stop-during-second-arm",
    ),
    pytest.param(
        _scripted({CURSOR: [preflight.ArmObservation("returned", result_bytes=MAX_RESULT_BYTES + 1, bundle_bytes=0)]}),
        ("returned", None), ("stopped", "result_limit_exceeded"), ["result_limit_exceeded"],
        id="second-arm-result-over-cap",
    ),
    pytest.param(
        _scripted({CLAUDE: [RuntimeError("private-monitor")]}),
        ("collection_fault", "observation-failed"), ("not_launched", "pair-stopped"), ["operator_cancelled"],
        id="first-arm-monitor-raises",
    ),
    pytest.param(
        _scripted({CURSOR: [preflight.ArmObservation("unknown", 0, 0)]}),
        ("returned", None), ("collection_fault", "observation-failed"), ["operator_cancelled"],
        id="second-arm-unknown-state",
    ),
    pytest.param(
        _scripted({CLAUDE: [preflight.ArmObservation("running", result_bytes=-1, bundle_bytes=0)]}),
        ("collection_fault", "observation-invalid:result_bytes"), ("not_launched", "pair-stopped"),
        ["operator_cancelled"],
        id="first-arm-invalid-observation",
    ),
])
def test_fault_dispositions_are_truthful_and_stops_confirmed(
    evidence, env, launch_args, inject, claude, cursor, stop_reasons,
):
    prepared = _prepare(evidence, env, launch_args)
    inject(launch_args)
    arms = launch_args["launcher"]
    result = preflight.launch_pair(prepared, evidence, **launch_args)

    assert result.dispositions == {CLAUDE: _disposition(*claude), CURSOR: _disposition(*cursor)}
    started = {p for p, d in result.dispositions.items() if d.stop_confirmed is not None}
    assert {c.args[1] for c in arms.request_stop.call_args_list} == started
    assert {c.args[1] for c in arms.confirm_stopped.call_args_list} == started
    assert result.ledger["stopped"] is True
    assert result.ledger["stop_reasons"] == stop_reasons
    assert result.faults == {name: (claude[0], cursor[0]).count(name) for name in NO_FAULTS}
    assert result.ledger["unconfirmed_stop_count"] == 0 and result.ledger["escalation_required"] is False
    assert result.launch_authority == "none"
    assert "private" not in repr(result)

    assert _remaining_authority(evidence, launch_args["ledger_dir"]) == {p: ("trial-stopped",) for p in PROVIDERS}
    launches = arms.launch.call_count
    again = preflight.launch_pair(prepared, evidence, **launch_args)
    assert arms.launch.call_count == launches
    assert {d.outcome for d in again.dispositions.values()} == {"not_launched"}
    assert again.faults == NO_FAULTS and again.timing == UNKNOWN_TIMING


def test_monitor_that_never_finishes_is_stopped_by_the_injected_clock(evidence, env, launch_args):
    prepared = _prepare(evidence, env, launch_args)
    _forever_running(CLAUDE)(launch_args)
    preflight.launch_pair(prepared, evidence, **launch_args)
    assert launch_args["clock"].now == pytest.approx(
        preflight.POLL_SECONDS * (1 + 1800 // preflight.POLL_SECONDS),
    )


@pytest.mark.parametrize("confirm", [False, RuntimeError("private-observer")])
def test_unconfirmed_stop_escalates(evidence, env, launch_args, confirm):
    prepared = _prepare(evidence, env, launch_args)
    _stop_during_second_arm(launch_args)
    arms = launch_args["launcher"]

    def confirm_stopped(rid, provider, arm_id):
        if provider == CURSOR:
            if isinstance(confirm, Exception):
                raise confirm
            return confirm
        return True

    arms.confirm_stopped.side_effect = confirm_stopped
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.dispositions == {
        CLAUDE: preflight.ArmDisposition("returned", (), stop_confirmed=True),
        CURSOR: preflight.ArmDisposition("stopped", ("operator_cancelled",), stop_confirmed=False),
    }
    assert result.ledger["unconfirmed_stop_count"] == 1
    assert result.ledger["escalation_required"] is True
    assert result.launch_authority == "none"
    assert _remaining_authority(evidence, launch_args["ledger_dir"]) == {p: ("trial-stopped",) for p in PROVIDERS}
    preflight.launch_pair(prepared, evidence, **launch_args)
    assert arms.launch.call_count == 2


@pytest.mark.parametrize("answer", [True, None, RuntimeError("private-operator")], ids=["set", "unknown", "raises"])
def test_operator_stop_before_first_arm_launches_nothing(evidence, env, launch_args, answer):
    prepared = _prepare(evidence, env, launch_args)
    launch_args["operator"].stop_requested.side_effect = [answer]
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.attempted == ()
    assert result.dispositions == {
        CLAUDE: preflight.ArmDisposition("not_launched", ("operator_cancelled",)),
        CURSOR: preflight.ArmDisposition("not_launched", ("pair-stopped",)),
    }
    snapshot = TrialLedger(launch_args["ledger_dir"]).snapshot()
    assert not snapshot.reservations and snapshot.total_attempts == 0
    assert result.ledger["stop_reasons"] == ["operator_cancelled"]
    launch_args["launcher"].launch.assert_not_called()
    launch_args["meter_probe"].observe.assert_not_called()


@pytest.mark.parametrize("target", PROVIDERS)
def test_stop_latched_during_meter_read_adds_no_reservation(evidence, env, launch_args, target):
    prepared = _prepare(evidence, env, launch_args)
    probes = iter(PROVIDERS)

    def observe():
        if next(probes) == target:
            launch_args["operator"].stop_requested.return_value = True
        return MeterObservation(True, True)

    launch_args["meter_probe"].observe.side_effect = observe
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    prior = PROVIDERS[:PROVIDERS.index(target)]
    assert result.attempted == prior
    assert [c.args[0] for c in launch_args["launcher"].launch.call_args_list] == list(prior)
    assert result.dispositions[target] == preflight.ArmDisposition("not_launched", ("operator_cancelled",))
    snapshot = TrialLedger(launch_args["ledger_dir"]).snapshot()
    assert [r.provider for r in snapshot.reservations.values()] == list(prior)
    assert snapshot.total_reserved == len(prior)
    if prior:
        assert result.dispositions[CLAUDE] == preflight.ArmDisposition("returned", (), True)


@pytest.mark.parametrize("answer", [True, None, RuntimeError()], ids=["set", "unknown", "raises"])
def test_stop_at_handoff_never_calls_launcher(evidence, launch_args, answer):
    operator = launch_args["operator"]

    class StopAfterReservation(TrialLedger):
        def snapshot(self):
            snapshot = super().snapshot()
            operator.stop_requested.side_effect = [answer]
            return snapshot

    ledger = StopAfterReservation(launch_args["ledger_dir"])
    _, auth, _, _ = preflight._load_evidence(evidence)
    launcher = FakeLauncher()
    decision = ledger.launch(auth, launcher, provider=CLAUDE, worst_case_cost=1, stop_requested=operator.stop_requested)
    assert not decision.allowed and decision.reasons == ("operator_cancelled",)
    snapshot = TrialLedger(launch_args["ledger_dir"]).snapshot()
    assert snapshot.reservations[decision.reservation_id].status is ReservationStatus.FAILED
    assert snapshot.total_reserved == snapshot.total_attempts == 1
    assert not snapshot.outstanding
    replay = ledger.launch(auth, launcher, provider=CLAUDE, worst_case_cost=1)
    assert not replay.allowed and "provider-limit-reached" in replay.reasons
    assert not launcher.calls


@pytest.mark.parametrize("answer,confirmed", [(True, True), (True, False), (None, True), (RuntimeError(), True)])
def test_operator_stop_after_claude_launch(evidence, env, launch_args, answer, confirmed):
    prepared = _prepare(evidence, env, launch_args)
    _stop_on_launch(launch_args, CLAUDE, answer)
    arms = launch_args["launcher"]
    arms.confirm_stopped.return_value = confirmed
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.attempted == (CLAUDE,)
    assert result.dispositions[CLAUDE] == preflight.ArmDisposition("stopped", ("operator_cancelled",), confirmed)
    assert result.dispositions[CURSOR].outcome == "not_launched"
    assert result.ledger["attempts"][CLAUDE] == "1/1"
    assert result.ledger["spend"]["reserved_worst_case"] == {CLAUDE: "1", CURSOR: "0", "total": "1"}
    assert result.ledger["escalation_required"] is not confirmed
    assert result.ledger["unconfirmed_stop_count"] == int(not confirmed)
    arms.request_stop.assert_called_once()
    assert preflight.launch_pair(prepared, evidence, **launch_args).dispositions[CLAUDE].reasons == ("trial-stopped",)
    arms.launch.assert_called_once()


def stop_after_return(monkeypatch, module, stop):
    watch = module._watch

    def watch_then_stop(*args, **kwargs):
        result = watch(*args, **kwargs)
        stop.return_value = True
        return result

    monkeypatch.setattr(module, "_watch", watch_then_stop)


@pytest.mark.parametrize(("on_return", "claude", "cursor", "launches"), [
    pytest.param(
        CURSOR,
        preflight.ArmDisposition("returned", (), stop_confirmed=True),
        preflight.ArmDisposition("stopped", ("operator_cancelled",), stop_confirmed=True),
        2, id="stop-read-with-second-arm-return",
    ),
    pytest.param(
        CLAUDE,
        preflight.ArmDisposition("stopped", ("operator_cancelled",), stop_confirmed=True),
        preflight.ArmDisposition("not_launched", ("pair-stopped",)),
        1, id="stop-read-with-first-arm-return",
    ),
    pytest.param(
        None,
        preflight.ArmDisposition("returned", (), stop_confirmed=True),
        preflight.ArmDisposition("not_launched", ("operator_cancelled",)),
        1, id="stop-between-arms",
    ),
])
def test_operator_stop_is_read_before_a_return_or_next_launch(
    evidence, env, launch_args, monkeypatch, on_return, claude, cursor, launches,
):
    prepared = _prepare(evidence, env, launch_args)
    arms = launch_args["launcher"]
    stop = launch_args["operator"].stop_requested

    def observe(provider, arm_id):
        if provider == on_return:
            stop.return_value = True
        return RETURNED

    if on_return is None:
        stop_after_return(monkeypatch, preflight, stop)
    else:
        arms.observe = observe
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.dispositions == {CLAUDE: claude, CURSOR: cursor}
    assert arms.launch.call_count == launches
    assert launch_args["meter_probe"].observe.call_count == launches
    started = {p for p, d in result.dispositions.items() if d.stop_confirmed is not None}
    assert {c.args[1] for c in arms.request_stop.call_args_list} == started
    assert {c.args[1] for c in arms.confirm_stopped.call_args_list} == started
    assert result.ledger["stop_reasons"] == ["operator_cancelled"]
    assert result.ledger["escalation_required"] is False
    assert _remaining_authority(evidence, launch_args["ledger_dir"]) == {p: ("trial-stopped",) for p in PROVIDERS}


def _failing_ledger(monkeypatch, *, write=None, sync=None):
    real = TrialLedger

    def ledger(path):
        kwargs = {}
        if write:
            kwargs["write"] = write
        if sync:
            kwargs["sync"] = sync
        return real(path, **kwargs)

    monkeypatch.setattr(preflight, "TrialLedger", ledger)


def test_timeout_stays_truthful_when_its_stop_write_fails(evidence, env, launch_args, monkeypatch):
    def write(fd, data):
        if b'"event":"stop_requested"' in data:
            raise OSError("disk full")
        os.write(fd, data)

    _failing_ledger(monkeypatch, write=write)
    prepared = _prepare(evidence, env, launch_args)
    _forever_running(CLAUDE)(launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.dispositions == {
        CLAUDE: preflight.ArmDisposition("timeout", ("timeout_exceeded",), stop_confirmed=False),
        CURSOR: preflight.ArmDisposition("not_launched", ("pair-stopped",)),
    }
    assert result.ledger["stop_reasons"] == ["timeout_exceeded"]
    assert result.ledger["escalation_required"] is True
    assert launch_args["launcher"].launch.call_count == 1


def test_unsynced_stop_confirmation_is_not_reported_confirmed(evidence, env, launch_args, monkeypatch):
    def sync(fd):
        try:
            data = os.pread(fd, 1 << 20, 0)
        except OSError:
            return
        lines = data.splitlines()
        if lines and b'"event":"stop_confirmed"' in lines[-1] and CURSOR.encode() in lines[-1]:
            raise OSError("sync failed")

    _failing_ledger(monkeypatch, sync=sync)
    prepared = _prepare(evidence, env, launch_args)
    _stop_during_second_arm(launch_args)
    result = preflight.launch_pair(prepared, evidence, **launch_args)
    assert result.dispositions == {
        CLAUDE: preflight.ArmDisposition("returned", (), stop_confirmed=True),
        CURSOR: preflight.ArmDisposition("stopped", ("operator_cancelled",), stop_confirmed=False),
    }
    assert result.ledger["stop_confirmation_reasons"] == ["ledger-write-failed"]
    assert result.ledger["unconfirmed_stop_count"] == 1
    assert result.ledger["escalation_required"] is True


def test_mismatched_payloads_never_launch(evidence, env, launch_args, monkeypatch):
    build = readiness.blinded_arm_payload

    def different(arm, **kwargs):
        payload = build(arm, **kwargs)
        if arm.provider == CURSOR:
            payload["limits"]["timeout_seconds"] -= 1
        return payload

    monkeypatch.setattr(readiness, "blinded_arm_payload", different)
    with pytest.raises(ValueError, match="payload-mismatch"):
        _prepare(evidence, env, launch_args)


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


SCRIPT = Path(preflight.__file__).resolve()
ROOT = SCRIPT.parents[1]
AUDIT_WRAPPER = """
import os, runpy, sys
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
FORBIDDEN = ("socket.", "subprocess.", "os.system", "os.exec", "os.posix_spawn", "os.fork", "sqlite3.",
             "urllib.", "http.", "os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.truncate",
             "os.chmod", "os.symlink", "os.link", "shutil.")

def hook(event, args):
    writing = event == "open" and (
        isinstance(args[1], str) and set(args[1]) & set("wax+") or isinstance(args[2], int) and args[2] & WRITE_FLAGS
    )
    if writing or event.startswith(FORBIDDEN):
        os.write(2, f"forbidden {event}\\n".encode())
        os._exit(97)

sys.addaudithook(hook)
script = sys.argv.pop(1)
sys.argv[0] = script
runpy.run_path(script, run_name="__main__")
"""


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size, p.read_bytes() if p.is_file() else b"")
        for p in sorted(root.rglob("*"))
    }


def _run(tmp_path: Path, *args: str, orch_db: Path | None = None) -> subprocess.CompletedProcess[str]:
    state = tmp_path / "state"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "ORCH_STATE_DIR": str(state),
        "ORCH_DB": str(orch_db or state / "orch.db"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [sys.executable, "-B", "-c", AUDIT_WRAPPER, str(SCRIPT), *args],
        cwd=tmp_path / "home", env=env, capture_output=True, text=True, timeout=60,
    )


@pytest.fixture
def sandbox(tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "state").mkdir()
    (tmp_path / "state/orch.db").write_bytes(b"SQLite format 3\x00private-queue")
    return tmp_path


def test_default_command_is_offline_and_read_only(sandbox, evidence):
    for arm in evidence["receipts"].values():
        arm["recorded_at"] = time.time() - 60
    evidence_file = sandbox / "home/evidence.json"
    evidence_file.write_text(json.dumps(evidence))
    before = _snapshot(sandbox)
    for args, code, decision, unknowns in (
        ((), 1, "no-go", list(preflight.INPUT_UNKNOWNS)),
        (("--evidence", str(evidence_file)), 0, "go", []),
    ):
        proc = _run(sandbox, *args)
        assert (proc.returncode, proc.stderr) == (code, "")
        out = proc.stdout.strip()
        assert out == redact(out) and "\n" not in out
        result = json.loads(out)
        assert result["decision"] == decision and result["input_unknowns"] == unknowns
        assert result["launch_permission"] == "none"
        assert result["residual_unknowns"] == list(preflight.RESIDUAL_UNKNOWNS)
        assert result["readiness"]["pair_enabled"] is result["readiness"]["launch_allowed"] is False
    assert _snapshot(sandbox) == before


def test_default_command_refuses_arms_beside_configured_queue(sandbox, evidence):
    custom = sandbox / "custom"
    for provider, arm in evidence["receipts"].items():
        arm["recorded_at"] = time.time() - 60
        for name in ("workspace_root", "datastore_root", "evidence_root"):
            arm["paths"][name] = str(custom / provider / name)
    evidence_file = sandbox / "home/evidence.json"
    evidence_file.write_text(json.dumps(evidence))
    for orch_db, code, refused in ((custom / "orch.db", 1, True), (None, 0, False)):
        proc = _run(sandbox, "--evidence", str(evidence_file), orch_db=orch_db)
        assert proc.returncode == code, proc.stdout
        refusals = {item["code"] for item in json.loads(proc.stdout)["readiness"]["refusals"]}
        assert ("production_destination" in refusals) is refused


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_default_command_rejects_nonstandard_numbers(sandbox, evidence, number):
    for arm in evidence["receipts"].values():
        arm["recorded_at"] = time.time() - 60
    evidence["receipts"][CLAUDE]["env_manifest"]["duration"] = number
    evidence_file = sandbox / "home/evidence.json"
    evidence_file.write_text(json.dumps(evidence))
    proc = _run(sandbox, "--evidence", str(evidence_file))
    assert proc.returncode == 1
    assert "evidence-invalid:evidence" in json.loads(proc.stdout)["reasons"]


def test_audit_wrapper_stops_a_write(sandbox):
    probe = sandbox / "home/probe.py"
    probe.write_text("open('written', 'w')\n")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", AUDIT_WRAPPER, str(probe)], cwd=sandbox, capture_output=True, text=True,
    )
    assert proc.returncode == 97 and "forbidden open" in proc.stderr
    assert not (sandbox / "written").exists()


@pytest.mark.parametrize(("name", "content"), [
    ("private-missing.json", None),
    ("private-bad.json", "{private-value"),
    ("private-list.json", '["private-value"]'),
    ("private-binary.json", b"\xffprivate-value"),
    ("private-null.json", "null"),
])
def test_default_command_reports_bad_evidence_without_echo(sandbox, name, content):
    path = sandbox / "home" / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif content is not None:
        path.write_text(content)
    proc = _run(sandbox, "--evidence", str(path))
    assert proc.returncode == 1
    result = json.loads(proc.stdout)
    assert result["decision"] == "no-go" and "evidence-invalid:evidence" in result["reasons"]
    for private in ("private", str(sandbox)):
        assert private not in proc.stdout + proc.stderr


def test_bad_arguments_are_not_echoed(sandbox):
    proc = _run(sandbox, "--approve", "private-value")
    assert proc.returncode == 2 and proc.stdout == ""
    assert "private-value" not in proc.stderr and "--approve" not in proc.stderr


def test_unsafe_render_exits_without_output(monkeypatch, capsys):
    unsafe = replace(preflight.assess(None, now=FIXTURE_NOW, env={}), reasons=("ghp_" + "x" * 32,))
    monkeypatch.setattr(preflight, "assess", lambda *args, **kwargs: unsafe)
    assert preflight.main([]) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == "unsafe canary assessment\n"


def test_cli_offers_no_decision_flags(monkeypatch):
    parsers = []

    def capture(self, argv):
        parsers.append(self)
        raise SystemExit(0)

    monkeypatch.setattr(preflight._Parser, "parse_args", capture)
    with pytest.raises(SystemExit):
        preflight.main([])
    options = {s for action in parsers[0]._actions for s in action.option_strings}
    assert options == {"-h", "--help", "--evidence"}


def test_cli_never_launches():
    functions = {node.name: node for node in ast.parse(SCRIPT.read_text()).body if isinstance(node, ast.FunctionDef)}
    pending = {"main"}
    while pending:
        function = functions.pop(pending.pop())
        names = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        assert names.isdisjoint({"launch_pair", "TrialLedger"})
        pending.update(names & functions.keys())


def test_preflight_import_boundary():
    tree = ast.parse(SCRIPT.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    forbidden = (
        "lib.dispatcher", "lib.dispatch", "lib.qa_cloud", "lib.qa_runners", "lib.qa_provider_eval",
        "lib.qa_trial_profiles", "lib.qa_mixed_policy", "lib.waiter", "lib.job_run", "lib.rule_engine",
        "lib.role_router", "lib.routing_settings", "lib.github", "lib.linear", "scripts.qa_provider_trial",
        "subprocess", "socket", "urllib", "http", "sqlite3",
    )
    assert not {name for name in imported if name.startswith(forbidden)}
    assert not {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} & AUTHORITY_FIELDS


def test_preflight_doc_lists_codes():
    doc = (ROOT / "docs/architecture/qa-trial-preflight.md").read_text()
    codes = {
        *preflight.INPUT_UNKNOWNS, *preflight.RESIDUAL_UNKNOWNS, "launch_permission", "go", "no-go",
        "prepare", "launch_pair", "payload-mismatch", "binding-replaced", "ledger-not-isolated", "pair-stopped",
        "returned", "refused", "bad_evidence", "timeout", "collection_fault", "failed_start", "stopped",
        "not_launched", "operator_cancelled", "escalation_required", "stop_confirmed", "observation-failed",
        "observation-invalid:<field>", "launch_authority", "stop_confirmation_reasons",
        "missing_data", "observation-missing:<field>", "faults", "timing", "unknown",
        "readiness-not-qualified", "manifest-digest-not-frozen", "control-not-frozen-clean",
        "receipt-revision-mismatch", "total-cap-exceeded", "amount-invalid", "evidence-invalid:<field>",
        "receipts", "target", "opt_in", "approval", "meter", "stop_capability",
    }
    for code in codes:
        assert f"`{code}`" in doc, code
    assert "\npython3 scripts/qa_trial_preflight.py --evidence FILE\n" in doc
    assert "env -u ORCH_DB" not in doc
