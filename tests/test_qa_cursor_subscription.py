from dataclasses import dataclass
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import qa_matched_browser as browser
from scripts import qa_cursor_subscription as pilot

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/qa_cursor_subscription.py"
RUNBOOK = ROOT / "docs/qa-cursor-subscription.md"
BROKEN_CLOUD_SEND = "grok cloud send -m <pin> --format json"
ACCOUNT = "a" * 16
HEAD = "b" * 40
ENVIRONMENT = "c" * 16
ARCHIVE = "d" * 64
RUN = "e" * 16
FIRST = "grok-2-example"
SECOND = "grok-10-example"
BRANCH = "qa/disposable-1"
MESSAGE = f"Verify git rev-parse HEAD equals {HEAD} before running the hosted control"
NOW = 1_800_000_000


def preflight(now=NOW):
    return {
        "account": ACCOUNT, "head": HEAD, "ranking": [FIRST, SECOND],
        "snapshot": {
            "account": ACCOUNT, "observed_at": now - 100, "personal": True, "overage_blocked": True,
            "options": [
                {"model": name, "kind": "pin", "available": True, "included": True}
                for name in (SECOND, FIRST)
            ],
        },
    }


def direct_preflight(now=NOW):
    base = preflight(now)
    base["snapshot"].update(paid_credits_blocked=True, topups_blocked=True)
    return {
        **base,
        "transport": "direct-cli",
        "cli": {
            "remote_stop_attended": True,
            "api_key_override": False,
            "substitution_blocked": True,
            "cloud_eligible": True,
        },
        "checkout": {
            "head": HEAD,
            "branch": BRANCH,
            "detached": False,
            "published": True,
            "remote_head": HEAD,
            "dirty": False,
            "untracked": False,
        },
    }


def cli(mode, raw):
    return subprocess.run([sys.executable, str(SCRIPT), mode], input=raw, capture_output=True, text=True, timeout=10)


def test_operator_ranking_wins_over_picker_order_and_version_numbers():
    result = cli("select", json.dumps(preflight(int(time.time()))))
    assert result.stderr == ""
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"selection": "rank-1"}


@pytest.mark.parametrize("change", [{"included": False}, {"available": False}, {"kind": "alias"}])
def test_skip_stronger_ineligible_variant_and_block_when_none_remain(change):
    packet = preflight()
    options = packet["snapshot"]["options"]
    options[1].update(change)
    assert pilot.select(packet, NOW).category == "rank-2"
    options[0]["available"] = False
    assert pilot.select(packet, NOW).category == "no-eligible-model"


@pytest.mark.parametrize("name", [None, "", "Auto", "auto", "default", "grok", "grok-latest", "grok-auto",
                                  "other-4", "not-grok-5", "grok-2-example-preview"])
def test_exact_approved_grok_only(name):
    packet = preflight()
    packet["ranking"] = [FIRST if name == "grok-2-example-preview" else name]
    packet["snapshot"]["options"] = [dict(packet["snapshot"]["options"][0], model=name)]
    assert not pilot.select(packet, NOW).category.startswith("rank-")


@pytest.mark.parametrize("change, reason", [
    ({"account": "f" * 16}, "wrong-account"), ({"personal": 1}, "wrong-account"),
    ({"observed_at": NOW - 3601}, "stale"), ({"observed_at": NOW + 1}, "stale"),
    ({"overage_blocked": False}, "spend-unprotected"), ({"overage_blocked": 1}, "spend-unprotected"),
    ({"options": []}, "no-eligible-model"),
])
def test_refuse_unsafe_snapshot(change, reason):
    packet = preflight()
    packet["snapshot"].update(change)
    assert pilot.select(packet, NOW).category == reason


def test_omissions_and_conflicting_picker_rows_block():
    packet = preflight()
    del packet["snapshot"]["overage_blocked"]
    assert pilot.select(packet, NOW).category == "spend-unprotected"
    packet = preflight()
    options = packet["snapshot"]["options"]
    options.append(dict(options[1], included=False))
    assert pilot.select(packet, NOW).category == "invalid-input"
    packet = preflight()
    del packet["ranking"]
    assert pilot.select(packet, NOW).category == "invalid-input"


@pytest.fixture(scope="module")
def summary(tmp_path_factory):
    from tests.test_qa_matched_browser import write_run

    root = tmp_path_factory.mktemp("synthetic-matrix")
    inputs = browser.manifest_inputs()
    manifest = browser.controls.build(inputs)
    observations = browser.controls.clean_observations(manifest, inputs)
    audit = browser.controls.audit(inputs, observations, manifest.digest)
    facts = {"title:4": "First", "title:6": "Second", "qa:5": "passed"}
    runs = []
    for case in manifest.cases:
        journey, size = browser.case_journey(case.journey)
        want = browser.requirement(journey, facts)
        for profile in case.slot_order:
            for grade in browser.PLANNED[case.variant]:
                seen = dict(want)
                if grade == "seeded":
                    seen[journey.fields[-1]] = "wrong"
                run = root / str(len(runs))
                submission = write_run(run, case.case_id, size, seen, seen, journey=journey)
                submission["verdict"] = "PASS" if seen == want else "FAIL"
                runs.append(dict(run=run, submission=submission, case=case.case_id, journey=case.journey,
                                 variant=case.variant, grade=grade, profile=profile, size=size, want=want))
    fault = dict(case=runs[0]["case"], profile=runs[0]["profile"], stage="precheck", label=browser.LABEL, scored=False)
    return browser.summarize(manifest, runs, audit, [fault], True, root / "controls")


def evidence(summary, now=NOW):
    common = {"run_id": RUN, "account": ACCOUNT, "head": HEAD, "recorded_at": now - 10}
    return {
        **preflight(now),
        "run": {"run_id": RUN, "account": ACCOUNT, "head": HEAD, "started_at": now - 60,
                "environment": ENVIRONMENT, "platform": "cursor-cloud", "personal": True,
                "selected": FIRST, "completed": True, "count": 1},
        "serving": {**common, "environment": ENVIRONMENT, "source": "execution", "complete": True, "models": [FIRST]},
        "billing": {**common, "final": True, "category": "included", "paid_credit_debit": 0, "new_charges": 0},
        "browser": {**common, "environment": ENVIRONMENT, "platform": "cursor-cloud", "archive_sha256": ARCHIVE},
        "retained": {"run_id": RUN, "archive_sha256": ARCHIVE, "summary": summary},
    }


def test_hosted_pilot_requires_separate_proofs_and_never_authorizes_cutover(summary):
    result = cli("audit", json.dumps(evidence(summary, int(time.time()))))
    assert result.stderr == ""
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "transport": "automation",
        "selection": "rank-1", "hosted": "verified", "served_model": "verified", "billing": "verified",
        "browser": "verified", "pilot": "verified", "defect_detection": "unscored",
        "automatic_cutover": "blocked",
        "production": {"duplicate_delivery": "unverified", "private_head_assignment": "unverified",
                       "result_collection": "unverified", "confirmed_cancellation": "unverified"},
    }


@pytest.mark.parametrize("section, change, dimension", [
    ("run", {"count": 2}, "hosted"), ("run", {"count": True}, "hosted"),
    ("run", {"account": "f" * 16}, "hosted"), ("run", {"head": "f" * 40}, "hosted"),
    ("run", {"personal": False}, "hosted"), ("run", {"platform": "local"}, "hosted"),
    ("run", {"completed": False}, "hosted"), ("run", {"started_at": NOW - 101}, "hosted"),
    ("run", {"selected": SECOND}, "served_model"),
    ("serving", {"complete": False}, "served_model"), ("serving", {"models": [FIRST, None]}, "served_model"),
    ("serving", {"source": "request"}, "served_model"), ("serving", {"models": []}, "served_model"),
    ("serving", {"models": [FIRST, SECOND]}, "served_model"), ("serving", {"models": ["auto"]}, "served_model"),
    ("serving", {"environment": "f" * 16}, "served_model"), ("serving", {"recorded_at": NOW - 61}, "served_model"),
    ("billing", {"account": "f" * 16}, "billing"), ("billing", {"category": "unknown"}, "billing"),
    ("billing", {"final": False}, "billing"), ("billing", {"new_charges": 1}, "billing"),
    ("billing", {"paid_credit_debit": 1}, "billing"), ("billing", {"paid_credit_debit": False}, "billing"),
    ("billing", {"extra": "private"}, "billing"), ("billing", {"recorded_at": NOW + 1}, "billing"),
    ("browser", {"platform": "local"}, "browser"), ("browser", {"environment": "f" * 16}, "browser"),
    ("retained", {"archive_sha256": "f" * 64}, "browser"), ("retained", {"summary": {}}, "browser"),
])
def test_contradictions_block_the_affected_dimension(summary, section, change, dimension):
    packet = evidence(summary)
    packet[section].update(change)
    report = pilot.audit(packet, NOW)
    assert report[dimension] == "failed"
    assert report["pilot"] == report["automatic_cutover"] == "blocked"
    if section == "billing":
        assert report["served_model"] == report["browser"] == "verified"


@pytest.mark.parametrize("section", ["serving", "billing", "browser", "retained"])
def test_missing_or_swapped_receipt_never_passes(summary, section):
    packet = evidence(summary)
    receipt = packet.pop(section)
    assert pilot.audit(packet, NOW)["pilot"] == "blocked"
    for key in receipt:
        packet[section] = {k: v for k, v in receipt.items() if k != key}
        assert pilot.audit(packet, NOW)["pilot"] == "blocked", key
    for key in {"run_id", "account", "head"} & receipt.keys():
        packet[section] = {**receipt, key: "f" * len(receipt[key])}
        assert pilot.audit(packet, NOW)["pilot"] == "blocked", key


def test_partial_and_inconsistent_browser_summary(summary):
    for path, value in [
        (["manifest_digest"], "other"), (["grades", "seeded:FAIL"], 0),
        (["matched_audit", "slots", "matched"], 35), (["runs_without_record"], 1),
        (["source_facts_unchanged"], False), (["external_requests"], 1),
        (["cases", next(iter(summary["cases"])), "runs", 0, "status"], "rejected"),
        (["controls", "scripted:rejected"], 1),
    ]:
        copy = json.loads(json.dumps(summary))
        row = copy
        for key in path[:-1]:
            row = row[key]
        row[path[-1]] = value
        assert pilot.audit(evidence(copy), NOW)["browser"] == "failed", path


def test_production_failures_survive_partial_or_unsupported_claims(summary):
    packet = evidence(summary)
    packet["production"] = {"duplicate_delivery": "failed", "confirmed_cancellation": "passed",
                            "result_collection": "private-path", "private-path": "failed"}
    report = pilot.audit(packet, NOW)
    assert report["production"] == {
        "duplicate_delivery": "failed", "private_head_assignment": "unverified",
        "result_collection": "unverified", "confirmed_cancellation": "unverified",
    }
    assert report["pilot"] == "verified"
    assert report["automatic_cutover"] == "blocked"
    del packet["serving"]
    assert pilot.audit(packet, NOW)["served_model"] == "unverified"


@pytest.mark.parametrize("raw", ['{"account": "private-path", "account": "other"}', '["private-path"]',
                                 '{"private-path":', '{"run": "private-path", "billing": [[]]}'])
def test_bad_input_cannot_leak_into_diagnostics(raw):
    result = cli("audit", raw)
    assert result.returncode == 2
    assert result.stderr == ""
    assert "private-path" not in result.stdout
    assert json.loads(result.stdout).get("pilot", "blocked") == "blocked"


def test_audit_recomputes_eligibility_and_rejects_ambiguous_evidence(summary):
    packet = evidence(summary)
    packet["snapshot"]["options"][1]["available"] = False
    report = pilot.audit(packet, NOW)
    assert report["selection"] == "rank-2" and report["served_model"] == "failed"
    packet["run"]["selected"] = SECOND
    packet["serving"]["models"] = [SECOND, SECOND]
    assert pilot.audit(packet, NOW)["pilot"] == "verified"
    packet["snapshot"]["overage_blocked"] = False
    assert pilot.audit(packet, NOW)["pilot"] == "blocked"
    packet = evidence(summary)
    packet["billing_conflict"] = {"new_charges": 1}
    assert pilot.audit(packet, NOW)["pilot"] == "blocked"


def test_contradictory_control_cannot_hide_behind_matching_totals(summary):
    packet = evidence(dict(summary, ok=False))
    assert pilot.audit(packet, NOW)["browser"] == "failed"
    packet = evidence(dict(summary, controls=dict(summary["controls"], **{"missing-proof:rejected": 0})))
    assert pilot.audit(packet, NOW)["browser"] == "failed"


def test_observed_duplicates_and_wrong_head_are_production_failures(summary):
    packet = evidence(summary)
    packet["run"].update(count=2, head="f" * 40)
    report = pilot.audit(packet, NOW)
    assert report["production"]["duplicate_delivery"] == "failed"
    assert report["production"]["private_head_assignment"] == "failed"
    assert report["automatic_cutover"] == "blocked"


def test_direct_single_overage_flag_cannot_qualify_a_subscription(summary):
    packet = direct_evidence(summary)
    packet["snapshot"] = preflight()["snapshot"]
    plan = {k: packet[k] for k in pilot.PREFLIGHT}
    assert pilot.select(plan, NOW).model is None
    # Even a settled, zero-charge receipt cannot establish future spending controls.
    assert pilot.audit(packet, NOW)["pilot"] == "blocked"
    assert pilot.select(preflight(), NOW).model == FIRST


@pytest.mark.parametrize("field,reason", [
    ("paid_credits_blocked", "paid-credits-unprotected"),
    ("topups_blocked", "topups-unprotected"),
    ("overage_blocked", "spend-unprotected"),
])
def test_direct_spend_controls_are_separate_and_strict(field, reason):
    for value in [None, False, 1, "true", "unknown"]:
        packet = direct_preflight()
        packet["snapshot"][field] = value
        assert pilot.select(packet, NOW) == pilot.Selection(reason, None, "direct-cli")

    packet = direct_preflight(int(time.time()))
    del packet["snapshot"][field]
    result = cli("select", json.dumps(packet))
    assert result.returncode == 2 and result.stderr == ""
    assert json.loads(result.stdout) == {
        "selection": reason, "phase": "preflight", "transport": "direct-cli",
    }


def test_direct_controls_cannot_transfer_to_another_account_or_legacy_transport():
    packet = direct_preflight()
    packet["account"] = "c" * 16
    assert pilot.select(packet, NOW).category == "wrong-account"
    legacy = preflight()
    legacy["snapshot"] = packet["snapshot"]
    assert pilot.select(legacy, NOW).category == "invalid-input"


def test_direct_preflight_passes_without_automation_fields():
    packet = direct_preflight(int(time.time()))
    assert not ({"automation", "trigger", "webhook", "schedule"} & packet.keys())
    result = cli("select", json.dumps(packet))
    assert result.stderr == ""
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "phase": "preflight", "selection": "rank-1", "transport": "direct-cli",
    }


def test_direct_preflight_retains_ranking_exact_grok_and_account_checks():
    packet = direct_preflight()
    packet["snapshot"]["options"][1]["included"] = False
    selection = pilot.select(packet, NOW)
    assert selection.category == "rank-2" and selection.model == SECOND
    packet["snapshot"]["options"][0]["available"] = False
    assert pilot.select(packet, NOW).category == "no-eligible-model"

    for bad_model in ("grok-auto", "grok-latest", "other-4"):
        packet = direct_preflight()
        packet["ranking"] = [bad_model]
        packet["snapshot"]["options"] = [dict(packet["snapshot"]["options"][0], model=bad_model)]
        assert pilot.select(packet, NOW).category == "no-eligible-model"

    for change, reason in (
        ({"account": "f" * 16}, "wrong-account"),
        ({"personal": False}, "wrong-account"),
        ({"personal": 1}, "wrong-account"),
        ({"observed_at": NOW - 3601}, "stale"),
        ({"overage_blocked": False}, "spend-unprotected"),
    ):
        packet = direct_preflight()
        packet["snapshot"].update(change)
        assert pilot.select(packet, NOW).category == reason


@pytest.mark.parametrize("change, reason", [
    ({"api_key_override": True}, "api-key-override"),
    ({"api_key_override": 0}, "api-key-override"),
    ({"api_key_override": "unknown"}, "api-key-override"),
    ({"substitution_blocked": False}, "substitution-risk"),
    ({"substitution_blocked": 1}, "substitution-risk"),
    ({"substitution_blocked": "unknown"}, "substitution-risk"),
    ({"cloud_eligible": False}, "cloud-ineligible"),
    ({"cloud_eligible": None}, "cloud-ineligible"),
    ({"remote_stop_attended": False}, "stop-unattended"),
    ({"remote_stop_attended": "yes"}, "stop-unattended"),
    ({"unknown_control": True}, "invalid-input"),
    ({"automation": True}, "invalid-input"),
])
def test_direct_preflight_blocks_unsafe_or_unknown_cli_controls(change, reason):
    packet = direct_preflight(int(time.time()))
    packet["cli"].update(change)
    selection = pilot.select(packet, int(time.time()))
    assert selection.category == reason and selection.model is None
    result = cli("select", json.dumps(packet))
    assert result.stderr == ""
    assert result.returncode == 2
    assert json.loads(result.stdout) == {
        "phase": "preflight", "selection": reason, "transport": "direct-cli",
    }


def test_direct_preflight_blocks_missing_cli_unknown_transport_and_automation_fields():
    packet = direct_preflight()
    del packet["cli"]
    assert pilot.select(packet, NOW).category == "invalid-input"

    for field, reason in (
        ("api_key_override", "api-key-override"),
        ("substitution_blocked", "substitution-risk"),
        ("cloud_eligible", "cloud-ineligible"),
        ("remote_stop_attended", "stop-unattended"),
    ):
        packet = direct_preflight()
        del packet["cli"][field]
        assert pilot.select(packet, NOW).category == reason

    for field in ("automation", "webhook"):
        packet = direct_preflight(int(time.time()))
        packet[field] = "private-path"
        assert pilot.select(packet, NOW).category == "invalid-input"
        result = cli("select", json.dumps(packet))
        assert result.returncode == 2 and result.stderr == ""
        assert "private-path" not in result.stdout

    for bad_transport in ("private-path", "", None, 123):
        packet = direct_preflight(int(time.time()))
        packet["transport"] = bad_transport
        assert pilot.select(packet, NOW).category == "invalid-input"
        result = cli("select", json.dumps(packet))
        assert result.returncode == 2 and result.stderr == ""
        assert "private-path" not in result.stdout

    legacy = preflight()
    legacy["transport"] = "automation"
    assert pilot.select(legacy, NOW).category == "rank-1"
    for forbidden in ("cli", "checkout"):
        bad_legacy = preflight()
        bad_legacy[forbidden] = direct_preflight()[forbidden]
        assert pilot.select(bad_legacy, NOW).category == "invalid-input"


def test_checkout_boundary_passes_clean_published_branch_at_reviewed_head():
    packet = direct_preflight()
    selection = pilot.select(packet, NOW)
    assert selection.category == "rank-1" and selection.model == FIRST


@pytest.mark.parametrize("change, reason", [
    ({"dirty": True}, "checkout-unsafe"),
    ({"untracked": True}, "checkout-unsafe"),
    ({"remote_head": "f" * 40}, "checkout-unsafe"),
    ({"published": False}, "checkout-unsafe"),
    ({"detached": True}, "checkout-unsafe"),
    ({"branch": "HEAD"}, "checkout-unsafe"),
    ({"branch": ""}, "checkout-unsafe"),
    ({"branch": ".hidden"}, "checkout-unsafe"),
    ({"branch": "qa/..bad"}, "checkout-unsafe"),
    ({"branch": "qa branch"}, "checkout-unsafe"),
    ({"branch": "unknown"}, "checkout-unsafe"),
    ({"head": "f" * 40}, "checkout-unsafe"),
    ({"head": "f" * 40, "remote_head": "f" * 40}, "checkout-unsafe"),
    ({"dirty": "unknown"}, "checkout-unsafe"),
    ({"dirty": 0}, "checkout-unsafe"),
    ({"dirty": None}, "checkout-unsafe"),
    ({"untracked": "unknown"}, "checkout-unsafe"),
    ({"untracked": 0}, "checkout-unsafe"),
    ({"untracked": None}, "checkout-unsafe"),
    ({"published": "unknown"}, "checkout-unsafe"),
    ({"published": 1}, "checkout-unsafe"),
    ({"detached": "unknown"}, "checkout-unsafe"),
    ({"detached": 0}, "checkout-unsafe"),
    ({"remote_head": "unknown"}, "checkout-unsafe"),
    ({"remote_head": None}, "checkout-unsafe"),
    ({"head": "unknown"}, "checkout-unsafe"),
    ({"branch": None}, "checkout-unsafe"),
    ({"push_option": True}, "invalid-input"),
])
def test_checkout_boundary_refuses_unsafe_or_unknown_states(change, reason):
    packet = direct_preflight(int(time.time()))
    packet["checkout"].update(change)
    selection = pilot.select(packet, int(time.time()))
    assert selection.category == reason and selection.model is None
    result = cli("select", json.dumps(packet))
    assert result.stderr == ""
    assert result.returncode == 2
    assert json.loads(result.stdout) == {
        "phase": "preflight", "selection": reason, "transport": "direct-cli",
    }


def test_checkout_boundary_refuses_missing_checkout_or_fields():
    packet = direct_preflight()
    del packet["checkout"]
    assert pilot.select(packet, NOW).category == "checkout-unsafe"

    for field in ("head", "branch", "detached", "published", "remote_head", "dirty", "untracked"):
        packet = direct_preflight()
        del packet["checkout"][field]
        assert pilot.select(packet, NOW).category == "checkout-unsafe", field


def direct_evidence(summary, now=NOW):
    common = {"run_id": RUN, "account": ACCOUNT, "head": HEAD, "transport": "direct-cli", "recorded_at": now - 10}
    return {
        **direct_preflight(now),
        "send": {
            "outcome": "accepted", "requested_model": FIRST, "local_exit": 0,
            "reconciled": False, "duplicate_send": False, "auto_retry": False,
        },
        "run": {
            "run_id": RUN, "account": ACCOUNT, "head": HEAD, "transport": "direct-cli",
            "started_at": now - 60, "environment": ENVIRONMENT, "platform": "cursor-cloud",
            "personal": True, "selected": FIRST, "completed": True, "count": 1,
        },
        "serving": {**common, "environment": ENVIRONMENT, "source": "execution", "complete": True, "models": [FIRST]},
        "billing": {**common, "final": True, "category": "included", "paid_credit_debit": 0, "new_charges": 0},
        "browser": {**common, "environment": ENVIRONMENT, "platform": "cursor-cloud", "archive_sha256": ARCHIVE},
        "retained": {"run_id": RUN, "transport": "direct-cli", "archive_sha256": ARCHIVE, "summary": summary},
    }


def direct_stop_evidence(now=NOW):
    return {
        **direct_preflight(now),
        "send": {
            "outcome": "uncertain", "requested_model": FIRST, "local_exit": 124,
            "reconciled": True, "duplicate_send": False, "auto_retry": False,
        },
        "run": {
            "run_id": RUN, "account": ACCOUNT, "head": HEAD, "transport": "direct-cli",
            "started_at": now - 60, "environment": ENVIRONMENT, "platform": "cursor-cloud",
            "personal": True, "selected": FIRST, "completed": False, "count": 1,
        },
        "stop": {
            "run_id": RUN, "account": ACCOUNT, "head": HEAD, "transport": "direct-cli",
            "recorded_at": now - 10, "attended": True, "ack": True,
            "remote_terminal_confirmed": True, "local_exit": 1,
        },
    }


def test_direct_cli_audit_blocks_legacy_automation_receipts(summary):
    now = int(time.time())
    direct_audit = evidence(summary, now) | direct_preflight(now)
    result = cli("audit", json.dumps(direct_audit))
    assert result.stderr == ""
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["transport"] == "direct-cli"
    assert report["selection"] == "rank-1"
    assert report["phase"] == "blocked"
    assert report["reconciliation"] == "failed"
    assert report["pilot"] == "blocked"
    assert report["automatic_cutover"] == "blocked"
    for dimension in ("hosted", "served_model", "billing", "browser"):
        assert report[dimension] == "failed", dimension
    assert pilot.select(direct_audit, now).category == "invalid-input"
    assert pilot.select(direct_audit, now).model is None

    upgraded_attempt = direct_audit | {"send": direct_evidence(summary, now)["send"]}
    upgraded_report = pilot.audit(upgraded_attempt, now)
    assert upgraded_report["transport"] == "direct-cli"
    assert upgraded_report["phase"] == "blocked"
    assert upgraded_report["pilot"] == "blocked"
    for dimension in ("hosted", "served_model", "billing", "browser"):
        assert upgraded_report[dimension] == "failed", dimension

    for extra in (
        {"transport": "direct-cli"},
        {"cli": direct_preflight(now)["cli"]},
        {"checkout": direct_preflight(now)["checkout"]},
        {"send": direct_evidence(summary, now)["send"]},
        {"stop": direct_stop_evidence(now)["stop"]},
        {"transport": "automation", "cli": direct_preflight(now)["cli"]},
        {"transport": "unknown"},
    ):
        blocked = pilot.audit(evidence(summary, now) | extra, now)
        assert blocked["selection"] == "invalid-input", extra
        assert blocked["pilot"] == "blocked", extra
        for dimension in ("hosted", "served_model", "billing", "browser"):
            assert blocked[dimension] == "failed", (extra, dimension)

    preflight_only = pilot.audit(direct_preflight(now), now)
    assert preflight_only["transport"] == "direct-cli"
    assert preflight_only["selection"] == "rank-1"
    assert preflight_only["phase"] == "preflight"
    assert preflight_only["reconciliation"] == "not-required"
    assert preflight_only["remote_stop"] == "unverified"
    assert preflight_only["pilot"] == "blocked"
    for dimension in ("hosted", "served_model", "billing", "browser"):
        assert preflight_only[dimension] == "unverified", dimension

    for legacy_extra in ({}, {"transport": "automation"}):
        legacy = cli("audit", json.dumps(evidence(summary, now) | legacy_extra))
        assert legacy.stderr == ""
        assert legacy.returncode == 0
        payload = json.loads(legacy.stdout)
        assert payload["transport"] == "automation"
        assert payload["pilot"] == "verified"
        assert payload["automatic_cutover"] == "blocked"
        assert payload["defect_detection"] == "unscored"


def test_direct_cli_lifecycle_phases_distinguish_preflight_uncertain_completion_and_stop(summary):
    now = int(time.time())

    pre = cli("audit", json.dumps(direct_preflight(now)))
    assert pre.stderr == "" and pre.returncode == 2
    assert json.loads(pre.stdout) == {
        "transport": "direct-cli", "phase": "preflight", "reconciliation": "not-required",
        "remote_stop": "unverified", "selection": "rank-1", "hosted": "unverified",
        "served_model": "unverified", "billing": "unverified", "browser": "unverified",
        "pilot": "blocked", "defect_detection": "unscored", "automatic_cutover": "blocked",
        "production": {"duplicate_delivery": "unverified", "private_head_assignment": "unverified",
                       "result_collection": "unverified", "confirmed_cancellation": "unverified"},
    }

    uncertain_packet = {
        **direct_preflight(now),
        "send": {
            "outcome": "uncertain", "requested_model": FIRST, "local_exit": 0,
            "reconciled": False, "duplicate_send": False, "auto_retry": False,
        },
    }
    uncertain = cli("audit", json.dumps(uncertain_packet))
    assert uncertain.stderr == "" and uncertain.returncode == 2
    uncertain_report = json.loads(uncertain.stdout)
    assert uncertain_report["phase"] == "uncertain-acceptance"
    assert uncertain_report["reconciliation"] == "required"
    assert uncertain_report["remote_stop"] == "unverified"
    assert uncertain_report["hosted"] == "unverified"
    assert uncertain_report["pilot"] == "blocked"

    completed = cli("audit", json.dumps(direct_evidence(summary, now)))
    assert completed.stderr == "" and completed.returncode == 0
    assert json.loads(completed.stdout) == {
        "transport": "direct-cli", "phase": "hosted-completion", "reconciliation": "not-required",
        "remote_stop": "unverified", "selection": "rank-1", "hosted": "verified",
        "served_model": "verified", "billing": "verified", "browser": "verified",
        "pilot": "verified", "defect_detection": "unscored", "automatic_cutover": "blocked",
        "production": {"duplicate_delivery": "unverified", "private_head_assignment": "unverified",
                       "result_collection": "unverified", "confirmed_cancellation": "unverified"},
    }

    reconciled_packet = direct_evidence(summary, now)
    reconciled_packet["send"].update(outcome="uncertain", local_exit=124, reconciled=True)
    reconciled_report = pilot.audit(reconciled_packet, now)
    assert reconciled_report["phase"] == "hosted-completion"
    assert reconciled_report["reconciliation"] == "reconciled"
    assert reconciled_report["pilot"] == "verified"

    stopped = cli("audit", json.dumps(direct_stop_evidence(now)))
    assert stopped.stderr == "" and stopped.returncode == 2
    stopped_report = json.loads(stopped.stdout)
    assert stopped_report["transport"] == "direct-cli"
    assert stopped_report["phase"] == "confirmed-remote-stop"
    assert stopped_report["reconciliation"] == "reconciled"
    assert stopped_report["remote_stop"] == "verified"
    assert stopped_report["pilot"] == "blocked"
    assert stopped_report["automatic_cutover"] == "blocked"
    assert stopped_report["defect_detection"] == "unscored"
    assert stopped_report["production"]["confirmed_cancellation"] == "unverified"


def test_uncertain_acceptance_requires_reconciliation_before_further_action(summary):
    packet = direct_evidence(summary)
    packet["send"].update(outcome="uncertain", reconciled=False, local_exit=0, requested_model=FIRST)
    report = pilot.audit(packet, NOW)
    assert report["phase"] == "uncertain-acceptance"
    assert report["reconciliation"] == "required"
    assert report["hosted"] == "failed"
    assert report["pilot"] == "blocked"
    assert report["automatic_cutover"] == "blocked"

    stop_packet = direct_stop_evidence()
    stop_packet["send"].update(outcome="uncertain", reconciled=False, local_exit=0)
    stop_report = pilot.audit(stop_packet, NOW)
    assert stop_report["phase"] == "uncertain-acceptance"
    assert stop_report["reconciliation"] == "required"
    assert stop_report["hosted"] == "failed"
    assert stop_report["remote_stop"] == "failed"
    assert stop_report["pilot"] == "blocked"


@pytest.mark.parametrize("change, marks_duplicate", [
    ({"duplicate_send": True}, True),
    ({"auto_retry": True}, True),
    ({"duplicate_send": 0}, False),
    ({"auto_retry": "no"}, False),
])
def test_direct_cli_blocks_duplicate_send_and_auto_retry(summary, change, marks_duplicate):
    packet = direct_evidence(summary)
    packet["send"].update(change)
    report = pilot.audit(packet, NOW)
    assert report["hosted"] == "failed"
    assert report["pilot"] == "blocked"
    assert report["phase"] == "blocked"
    assert report["automatic_cutover"] == "blocked"
    expected_dup = "failed" if marks_duplicate else "unverified"
    assert report["production"]["duplicate_delivery"] == expected_dup

    send_only = {**direct_preflight(), "send": {**packet["send"]}}
    send_report = pilot.audit(send_only, NOW)
    assert send_report["hosted"] == "failed"
    assert send_report["pilot"] == "blocked"
    assert send_report["production"]["duplicate_delivery"] == expected_dup


def test_local_exit_stop_ack_and_requested_pin_cannot_prove_stop_or_served_model(summary):
    unconfirmed = direct_stop_evidence()
    unconfirmed["stop"].update(ack=True, local_exit=0, remote_terminal_confirmed=False)
    report = pilot.audit(unconfirmed, NOW)
    assert report["phase"] != "confirmed-remote-stop"
    assert report["phase"] == "blocked"
    assert report["remote_stop"] == "failed"
    assert report["pilot"] == "blocked"
    assert report["automatic_cutover"] == "blocked"
    assert report["production"]["confirmed_cancellation"] == "unverified"

    for bad_stop in (
        {"attended": False},
        {"remote_terminal_confirmed": 1},
        {"ack": 1},
        {"local_exit": True},
        {"recorded_at": NOW - 61},
        {"recorded_at": NOW + 1},
        {"run_id": "f" * 16},
        {"account": "f" * 16},
        {"head": "f" * 40},
        {"transport": "automation"},
    ):
        packet = direct_stop_evidence()
        packet["stop"].update(bad_stop)
        bad_report = pilot.audit(packet, NOW)
        assert bad_report["phase"] == "blocked", bad_stop
        assert bad_report["remote_stop"] == "failed", bad_stop
        assert bad_report["pilot"] == "blocked", bad_stop

    stop_no_transport = direct_stop_evidence()
    del stop_no_transport["stop"]["transport"]
    stop_no_transport_report = pilot.audit(stop_no_transport, NOW)
    assert stop_no_transport_report["phase"] == "blocked"
    assert stop_no_transport_report["remote_stop"] == "failed"
    assert stop_no_transport_report["pilot"] == "blocked"

    contradictory = direct_evidence(summary)
    contradictory["stop"] = direct_stop_evidence()["stop"]
    contra_report = pilot.audit(contradictory, NOW)
    assert contra_report["phase"] == "blocked"
    assert contra_report["hosted"] == "failed"
    assert contra_report["remote_stop"] == "failed"
    assert contra_report["pilot"] == "blocked"

    no_serving = direct_evidence(summary)
    del no_serving["serving"]
    no_serving_report = pilot.audit(no_serving, NOW)
    assert no_serving_report["served_model"] == "unverified"
    assert no_serving_report["pilot"] == "blocked"
    assert no_serving_report["phase"] == "blocked"

    for bad_model_case in (
        ("serving", {"source": "request"}),
        ("serving", {"models": [SECOND]}),
        ("send", {"requested_model": SECOND}),
    ):
        section, change = bad_model_case
        packet = direct_evidence(summary)
        packet[section].update(change)
        bad_model_report = pilot.audit(packet, NOW)
        assert bad_model_report["served_model"] == "failed", bad_model_case
        assert bad_model_report["pilot"] == "blocked", bad_model_case
        assert bad_model_report["phase"] == "blocked", bad_model_case


@pytest.mark.parametrize("section, dimension", [
    ("run", "hosted"),
    ("serving", "served_model"),
    ("billing", "billing"),
    ("browser", "browser"),
    ("retained", "browser"),
])
def test_direct_cli_rejects_crossed_automation_receipts_both_directions(summary, section, dimension):
    missing_transport = direct_evidence(summary)
    del missing_transport[section]["transport"]
    report = pilot.audit(missing_transport, NOW)
    assert report[dimension] == "failed"
    assert report["pilot"] == "blocked"
    assert report["phase"] == "blocked"

    automation_transport = direct_evidence(summary)
    automation_transport[section]["transport"] = "automation"
    report = pilot.audit(automation_transport, NOW)
    assert report[dimension] == "failed"
    assert report["pilot"] == "blocked"
    assert report["phase"] == "blocked"

    for legacy_extra in ({}, {"transport": "automation"}):
        legacy = evidence(summary) | legacy_extra
        legacy[section] = {**legacy[section], "transport": "direct-cli"}
        legacy_report = pilot.audit(legacy, NOW)
        assert legacy_report["transport"] == "automation"
        assert legacy_report[dimension] == "failed"
        assert legacy_report["pilot"] == "blocked"


def test_direct_cli_rejects_missing_data_wrong_model_binding_mismatch_and_paid_credits(summary):
    for section in ("send", "run", "serving", "billing", "browser", "retained"):
        packet = direct_evidence(summary)
        receipt = packet.pop(section)
        assert pilot.audit(packet, NOW)["pilot"] == "blocked", section
        for key in receipt:
            packet[section] = {k: v for k, v in receipt.items() if k != key}
            assert pilot.audit(packet, NOW)["pilot"] == "blocked", (section, key)
        for key in {"run_id", "account", "head"} & receipt.keys():
            packet[section] = {**receipt, key: "f" * len(receipt[key])}
            assert pilot.audit(packet, NOW)["pilot"] == "blocked", (section, key)

    for section, change, dimension in (
        ("run", {"selected": SECOND}, "served_model"),
        ("serving", {"models": [FIRST, SECOND]}, "served_model"),
        ("serving", {"models": ["auto"]}, "served_model"),
        ("serving", {"environment": "f" * 16}, "served_model"),
        ("billing", {"paid_credit_debit": 1}, "billing"),
        ("billing", {"paid_credit_debit": False}, "billing"),
        ("billing", {"new_charges": 1}, "billing"),
        ("billing", {"category": "on-demand"}, "billing"),
        ("billing", {"final": False}, "billing"),
        ("browser", {"environment": "f" * 16}, "browser"),
        ("retained", {"archive_sha256": "f" * 64}, "browser"),
        ("retained", {"summary": {}}, "browser"),
    ):
        packet = direct_evidence(summary)
        packet[section].update(change)
        report = pilot.audit(packet, NOW)
        assert report[dimension] == "failed", (section, change)
        assert report["pilot"] == "blocked", (section, change)
        assert report["phase"] == "blocked", (section, change)
        if section == "billing":
            assert report["hosted"] == report["served_model"] == report["browser"] == "verified"


def test_direct_cli_successful_control_never_authorizes_production_or_scores_judgment(summary):
    packet = direct_evidence(summary)
    packet["production"] = {
        "duplicate_delivery": "passed",
        "private_head_assignment": "verified",
        "result_collection": "failed",
        "confirmed_cancellation": "verified",
    }
    report = pilot.audit(packet, NOW)
    assert report["transport"] == "direct-cli"
    assert report["phase"] == "hosted-completion"
    assert report["pilot"] == "verified"
    assert report["defect_detection"] == "unscored"
    assert report["automatic_cutover"] == "blocked"
    assert report["production"] == {
        "duplicate_delivery": "unverified",
        "private_head_assignment": "unverified",
        "result_collection": "failed",
        "confirmed_cancellation": "unverified",
    }


@dataclass(frozen=True)
class ParsedCloudSend:
    argv: tuple[str, ...]
    model: str | None
    message: str | None
    output_format: str | None
    short_flags: tuple[str, ...]
    errors: tuple[str, ...]


def parse_cloud_send(command: str) -> ParsedCloudSend:
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return ParsedCloudSend((), None, None, None, (), ("invalid-shell-quoting",))
    if tokens[:3] != ["grok", "cloud", "send"]:
        return ParsedCloudSend(tuple(tokens), None, None, None, (), ("invalid-command",))

    slots: dict[str, str | None] = {"model": None, "message": None, "format": None}
    flag_map = {"--model": "model", "--message": "message", "-m": "message", "--format": "format"}
    short_flags: list[str] = []
    errors: list[str] = []
    index = 3
    while index < len(tokens):
        token = tokens[index]
        if "=" in token and token.split("=", 1)[0] in flag_map:
            flag, value = token.split("=", 1)
            index += 1
        elif token in flag_map:
            flag = token
            if index + 1 >= len(tokens):
                errors.append(f"missing-value:{flag}")
                break
            value = tokens[index + 1]
            index += 2
        elif token.startswith("-"):
            errors.append(f"unknown-flag:{token}")
            index += 1
            continue
        else:
            errors.append(f"unexpected-arg:{token}")
            index += 1
            continue

        if flag == "-m":
            short_flags.append(flag)
        slot = flag_map[flag]
        if slots[slot] is not None:
            errors.append(f"duplicate-flag:{slot}")
        slots[slot] = value

    return ParsedCloudSend(
        argv=tuple(tokens),
        model=slots["model"],
        message=slots["message"],
        output_format=slots["format"],
        short_flags=tuple(short_flags),
        errors=tuple(errors),
    )


def validate_cloud_send_example(
    template: str, *, model: str, message: str
) -> tuple[ParsedCloudSend, list[str]]:
    values = {"pin": model, "message": message}
    rendered = re.sub(r"<(pin|message)>", lambda match: values[match.group(1)], template)
    parsed = parse_cloud_send(rendered)
    issues = list(parsed.errors)
    if parsed.short_flags:
        issues.append("ambiguous-short-flag")
    if parsed.model is None:
        issues.append("missing-model")
    elif parsed.model != model or not pilot._grok_pin(parsed.model):
        issues.append("wrong-model")
    if parsed.message is None:
        issues.append("missing-message")
    elif parsed.message != message or not parsed.message.strip():
        issues.append("wrong-message")
    if parsed.model is not None and parsed.model == parsed.message:
        issues.append("model-equals-message")
    if parsed.output_format != "json":
        issues.append("missing-json-format")
    return parsed, issues


def direct_cli_runbook_section() -> str:
    text = RUNBOOK.read_text(encoding="utf-8")
    start = text.index("## Direct CLI run")
    end = text.index("## Legacy native automation path")
    return text[start:end]


def documented_cloud_send_example() -> str:
    examples = re.findall(r"`(grok cloud send [^`]+)`", direct_cli_runbook_section())
    assert len(examples) == 1, examples
    return examples[0]


def test_direct_cli_runbook_example_pins_model_separately_from_spaced_message():
    selection = pilot.select(direct_preflight(), NOW)
    assert selection.category == "rank-1" and selection.model == FIRST
    example = documented_cloud_send_example()

    parsed, issues = validate_cloud_send_example(example, model=selection.model, message=MESSAGE)
    assert issues == []
    assert parsed.short_flags == ()
    assert parsed.model == FIRST
    assert parsed.message == MESSAGE
    assert parsed.output_format == "json"
    assert len(parsed.argv) == 9
    assert MESSAGE in parsed.argv

    section = direct_cli_runbook_section()
    assert "`-m`/`--model`" not in section
    assert "`--model`" in section and "`--message`" in section

    rank2_packet = direct_preflight()
    rank2_packet["snapshot"]["options"][1]["included"] = False
    rank2 = pilot.select(rank2_packet, NOW)
    assert rank2.category == "rank-2" and rank2.model == SECOND
    spaced_literal = f"Verify `git rev-parse HEAD` equals {HEAD} before $private control"
    parsed_rank2, issues_rank2 = validate_cloud_send_example(
        example, model=rank2.model, message=spaced_literal
    )
    assert issues_rank2 == []
    assert parsed_rank2.model == SECOND
    assert parsed_rank2.message == spaced_literal
    assert parsed_rank2.output_format == "json"
    assert len(parsed_rank2.argv) == 9

    normalized = " ".join(section.split())
    for required_control in (
        "git rev-parse HEAD",
        "named published branch identical to its remote",
        "clean working tree including no untracked files",
        "included-only spend protection",
        "no silent substitution outside the approved Grok choices",
        "attended remote stop control",
        "uncertain acceptance",
        "reconciliation before any further action",
    ):
        assert required_control in normalized, required_control


def test_direct_cli_runbook_check_rejects_broken_swapped_and_missing_examples():
    broken_parsed, broken_issues = validate_cloud_send_example(
        BROKEN_CLOUD_SEND, model=FIRST, message=MESSAGE
    )
    assert broken_parsed.model is None
    assert broken_parsed.message == FIRST
    assert broken_parsed.short_flags == ("-m",)
    assert {"ambiguous-short-flag", "missing-model", "wrong-message"} <= set(broken_issues)

    documented = documented_cloud_send_example()
    swapped_doc = documented.replace("<pin>", MESSAGE).replace("<message>", FIRST)
    _, swapped_doc_issues = validate_cloud_send_example(swapped_doc, model=FIRST, message=MESSAGE)
    assert {"wrong-model", "wrong-message"} <= set(swapped_doc_issues)


@pytest.mark.parametrize("bad_template, expected_issue", [
    (BROKEN_CLOUD_SEND, "missing-model"),
    ("grok cloud send --model '<message>' --message '<pin>' --format json", "wrong-model"),
    ("grok cloud send --model '<pin>' --message '<pin>' --format json", "model-equals-message"),
    ("grok cloud send --model '<pin>' -m '<message>' --format json", "ambiguous-short-flag"),
    ("grok cloud send --model '<pin>' --message <message> --format json", "wrong-message"),
    ("grok cloud send --message '<message>' --format json", "missing-model"),
    ("grok cloud send --model '<pin>' --format json", "missing-message"),
    ("grok cloud send --model '<pin>' --message '<message>'", "missing-json-format"),
    ("grok cloud send --model '<pin>' --message '<message>' --format text", "missing-json-format"),
    ("grok cloud send --model '' --message '<message>' --format json", "wrong-model"),
    ("grok cloud send --model '<pin>' --message '' --format json", "wrong-message"),
    ("grok cloud send --model --message '<message>' --format json", "wrong-model"),
    ("grok cloud send --model '<pin>' --message", "missing-message"),
    ("grok cloud send --model 'auto' --message '<message>' --format json", "wrong-model"),
    ("grok cloud send --model 'grok-auto' --message '<message>' --format json", "wrong-model"),
    (f"grok cloud send --model '{SECOND}' --message '<message>' --format json", "wrong-model"),
    ("grok cloud send --model '<pin>' --message '<message>' --format json --push", "unknown-flag:--push"),
    ("grok cloud send --model '<pin>' --message '<message>' --format json --session old", "unknown-flag:--session"),
])
def test_direct_cli_runbook_check_rejects_invalid_variants(bad_template, expected_issue):
    _, issues = validate_cloud_send_example(bad_template, model=FIRST, message=MESSAGE)
    assert expected_issue in issues


def test_monitor_only_is_explicit_and_never_proves_a_remote_stop(summary):
    packet = direct_evidence(summary)
    packet["cli"].update(monitor_only=True, remote_stop_attended=False)
    report = pilot.audit(packet, NOW)
    assert report["pilot"] == "verified"
    assert report["automatic_cutover"] == "blocked"
    packet["cli"]["remote_stop_attended"] = True
    assert pilot.audit(packet, NOW)["pilot"] == "blocked"
    stopped = direct_stop_evidence()
    stopped["cli"].update(monitor_only=True, remote_stop_attended=False)
    assert pilot.audit(stopped, NOW)["remote_stop"] == "failed"


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("exit_code", [0, 1, 124])
def test_subscription_control_one_reservation_even_on_uncertainty(monkeypatch, tmp_path, exit_code, defer):
    import hashlib
    import os
    from scripts import qa_cursor_once as control

    home, grok_home, root, state = [tmp_path / name for name in ("profile", "grok_home", "checkout", "state")]
    for directory in (home, grok_home, root):
        directory.mkdir()
    binary = tmp_path / "grok"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    for k in list(os.environ):
        if control.planner._API_KEY_OVERRIDE_RE.search(k) or k == "GROK_HOME":
            monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("UNRELATED", "do-not-copy")
    packet = receipt_control(int(time.time())) if defer else direct_preflight(int(time.time()))
    tag = control.profile_tag(control.planner.ChildProfile(home, grok_home))
    packet["account"] = packet["snapshot"]["account"] = tag
    if not defer:
        packet["cli"].update(remote_stop_attended=False, monitor_only=True)
        packet["ranking"] = [control.MODEL]
        packet["snapshot"]["options"] = [dict(model=control.MODEL, kind="pin", available=True, included=True)]
    calls = []

    def send(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["cwd"] == root
        assert "UNRELATED" not in kwargs["env"]
        assert kwargs["env"]["GROK_HOME"] == str(grok_home)
        assert cmd == [str(binary), "cloud", "send", "--model", "grok-4.7", "--message",
                       control.TASK.format(head=HEAD), "--format", "json"]
        if exit_code == 124:
            raise subprocess.TimeoutExpired(cmd, 120)
        kwargs["stdout"].write(b'{"private":true}')
        return subprocess.CompletedProcess(cmd, exit_code, stderr=b"repository not found PRIVATE-DATA")

    monkeypatch.setattr(control.subprocess, "run", send)
    launch = lambda: control.once(packet, binary, home, grok_home, root, state)
    for flag in ("paid_credits_blocked", "topups_blocked", "overage_blocked"):
        packet["snapshot"][flag] = False
        assert launch() == "preflight-refused"
        packet["snapshot"][flag] = True
    assert control.once(packet, binary, grok_home, home, root, state) == "profile-refused"
    assert launch() == "binary-refused"
    monkeypatch.setattr(control, "DIGEST", hashlib.sha256(binary.read_bytes()).hexdigest())
    def refuse_child(path, checkout, child):
        assert child["HOME"] == str(home) and child["GROK_HOME"] == str(grok_home)
        assert child["GIT_CONFIG_NOSYSTEM"] == "1" and "UNRELATED" not in child
        raise subprocess.CalledProcessError(128, "git", stderr=b"could not read username PRIVATE-DATA")

    monkeypatch.setattr(control, "published", refuse_child)
    assert launch() == "checkout-refused-git-access"
    assert not state.exists() and not calls
    monkeypatch.setattr(control, "published", lambda *_: False)
    assert launch() == "checkout-refused"
    assert not state.exists() and not calls
    monkeypatch.setattr(control, "published", lambda *_: True)
    assert launch() == ("reconcile-reply" if exit_code == 0 else "reconcile-uncertain")
    assert state.stat().st_mode & 0o777 == 0o700
    if exit_code == 124:
        assert not (state / "exit.json").exists()
    else:
        assert json.loads((state / "exit.json").read_text()) == {"local_exit": exit_code}
    if exit_code:
        category = "timeout" if exit_code == 124 else "git-access"
        assert json.loads((state / "failure.json").read_text()) == {"category": category}
    else:
        assert not (state / "failure.json").exists()
    assert launch() == "already-reserved"
    assert len(calls) == 1


def test_control_checkout_checks_real_local_branch_and_published_head(tmp_path, monkeypatch):
    from scripts import qa_cursor_once as control

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q", "-b", BRANCH)
    git("remote", "add", "origin", "https://github.com/maxharris1/factory.git")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-q", "--allow-empty", "-m", "test")
    head = git("rev-parse", "HEAD")
    checkout = {"head": head, "branch": BRANCH}
    reply = subprocess.CompletedProcess([], 0, stdout=f"{head}\trefs/heads/{BRANCH}\n".encode())
    original = subprocess.run

    def remote(cmd, **kwargs):
        if "ls-remote" in cmd and "--get-url" not in cmd:
            assert "GIT_DIR" not in kwargs["env"]
            assert "GIT_CONFIG_COUNT" not in kwargs["env"]
            assert cmd[-2:] == ["origin", f"refs/heads/{BRANCH}"]
            return reply
        return original(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", remote)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "invalid")
    home = tmp_path.parent / (tmp_path.name + "-operator")
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert control.published(tmp_path, checkout)
    config = home / ".gitconfig"
    config.write_text(f' [url "{tmp_path.as_uri()}/"]\n  insteadOf = https://github.com/\n')
    assert not control.published(tmp_path, checkout)
    config.unlink()
    reply.stdout = b""
    assert not control.published(tmp_path, checkout)
    reply.stdout = f"{head}\trefs/heads/{BRANCH}\n".encode()
    (tmp_path / "untracked").touch()
    assert not control.published(tmp_path, checkout)


def receipt_control(now=NOW):
    packet = direct_preflight(now)
    packet["cli"].update(monitor_only=True, remote_stop_attended=False,
                         verify_after_run=True, substitution_blocked=None)
    packet["ranking"] = ["grok-4.7"]
    packet["snapshot"]["options"] = [dict(model="grok-4.7", kind="pin", available=True, included=None)]
    return packet


def test_receipt_control_requires_explicit_monitoring_and_one_pin():
    assert pilot.select(receipt_control(), NOW).model == "grok-4.7"
    for override in ({"verify_after_run": 1}, {"monitor_only": False}, {"remote_stop_attended": True},
                     {"api_key_override": True}, {"cloud_eligible": False}, {"substitution_blocked": False}):
        packet = receipt_control()
        packet["cli"].update(override)
        assert pilot.select(packet, NOW).model is None, override
    for key in ("verify_after_run", "monitor_only", "substitution_blocked"):
        packet = receipt_control()
        del packet["cli"][key]
        assert pilot.select(packet, NOW).model is None
    for flag in ("paid_credits_blocked", "topups_blocked", "overage_blocked"):
        packet = receipt_control()
        packet["snapshot"][flag] = None
        assert pilot.select(packet, NOW).model is None
    for change in ({"available": False}, {"included": False}, {"kind": "alias"}, {"model": SECOND}):
        packet = receipt_control()
        packet["snapshot"]["options"][0].update(change)
        packet["ranking"] = [packet["snapshot"]["options"][0]["model"]]
        assert pilot.select(packet, NOW).model is None
    packet = receipt_control()
    packet["ranking"].append(SECOND)
    assert pilot.select(packet, NOW).model is None
    packet = receipt_control()
    packet["snapshot"]["options"].append(dict(model=SECOND, kind="pin", available=True, included=True))
    assert pilot.select(packet, NOW).model is None


def test_receipt_control_qualifies_only_on_actual_execution_and_final_included_bill(summary):
    packet = direct_evidence(summary) | receipt_control()
    packet["serving"]["models"] = ["grok-4.7"]
    packet["run"]["selected"] = packet["send"]["requested_model"] = "grok-4.7"
    report = pilot.audit(packet, NOW)
    assert report["pilot"] == "verified"
    assert report["automatic_cutover"] == "blocked"
    for section in ("serving", "billing", "retained"):
        assert pilot.audit({k: v for k, v in packet.items() if k != section}, NOW)["pilot"] == "blocked"
    for section, change in (("serving", {"models": ["auto"]}), ("serving", {"models": ["grok-4.7", SECOND]}),
                            ("serving", {"source": "request"}), ("billing", {"final": False}),
                            ("billing", {"paid_credit_debit": 1}), ("billing", {"new_charges": 1}),
                            ("billing", {"category": "unknown"})):
        assert pilot.audit(packet | {section: packet[section] | change}, NOW)["pilot"] == "blocked"


def test_visibility_comparison_never_sends_or_prints_errors(tmp_path, monkeypatch):
    from scripts import qa_cursor_once as control

    monkeypatch.setattr(control.planner, "child_env", lambda *a, **k: (("HOME", "isolated"),))
    monkeypatch.setattr(control.planner, "_git", lambda *a: "refs/heads/test")
    def visibility(root, checkout, env):
        if env is None:
            return True
        assert env == {"HOME": "isolated"}
        raise subprocess.CalledProcessError(128, "git", stderr=b"PRIVATE could not read username")
    monkeypatch.setattr(control, "published", visibility)
    assert control.check_checkout(tmp_path, tmp_path, tmp_path) == "operator=ok isolated=git-access"
    assert not list(tmp_path.iterdir())
