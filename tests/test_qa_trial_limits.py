from __future__ import annotations

import ast
import dataclasses
from decimal import Decimal
from pathlib import Path

import pytest

from lib import qa_trial_limits as limits
from lib.qa_trial_limits import (
    BudgetApproval,
    MeterObservation,
    OperatorOptIn,
    PreflightAuthorization,
    StopCapability,
    TrialTarget,
    check_launch_budget,
    guarded_launch,
    parse_non_negative_amount,
    parse_positive_amount,
    validate_preflight,
)

REV = "a" * 40
DIGEST = "sha256:" + "b" * 64


class FakeLauncher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Decimal]] = []

    def launch(self, provider: str, worst_case_cost: Decimal) -> str:
        self.calls.append((provider, worst_case_cost))
        return f"arm-{len(self.calls)}"


class FakeMeterProbe:
    def __init__(self, result: object) -> None:
        self.result = result

    def observe(self) -> object:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def good_auth(**changes: object) -> PreflightAuthorization:
    auth = PreflightAuthorization(
        target=TrialTarget(REV, DIGEST),
        opt_in=OperatorOptIn(True, REV, DIGEST),
        approval=BudgetApproval(True, REV, DIGEST, {"claude-cloud": 5, "cursor-cloud": 5}, Decimal("8")),
        meter=MeterObservation(available=True, trustworthy=True),
        stop_capability=StopCapability(frozenset({"claude-cloud", "cursor-cloud"})),
    )
    return dataclasses.replace(auth, **changes)


def approval(**changes: object) -> BudgetApproval:
    return dataclasses.replace(good_auth().approval, **changes)


def test_frozen_limits_match_the_trial_runbook() -> None:
    assert limits.TRIAL_PROVIDERS == ("claude-cloud", "cursor-cloud")
    assert (limits.MAX_ATTEMPTS_PER_PROVIDER, limits.MAX_TOTAL_ATTEMPTS) == (1, 2)
    assert limits.MAX_ARM_TIMEOUT_SECONDS == 1800
    assert (limits.MAX_RESULT_BYTES, limits.MAX_BUNDLE_BYTES) == (1024 * 1024, 500 * 1024 * 1024)


@pytest.mark.parametrize("value", [None, True, False, "5", 0, -1, Decimal("-0.01"), float("nan"), float("inf"), Decimal("NaN"), Decimal("-Infinity"), object()])
def test_parse_positive_amount_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        parse_positive_amount(value)


def test_parse_amounts_accept_exact_numbers() -> None:
    assert parse_positive_amount(0.1) == Decimal("0.1")
    assert parse_positive_amount(3) == Decimal(3)
    assert parse_non_negative_amount(0) == Decimal(0)
    with pytest.raises(ValueError):
        parse_non_negative_amount(-1)


def test_complete_authorization_is_allowed() -> None:
    decision = validate_preflight(good_auth())
    assert decision.allowed and decision.reasons == ()
    assert decision.budget.provider_caps == {"claude-cloud": Decimal(5), "cursor-cloud": Decimal(5)}
    assert decision.budget.total_cap == Decimal(8)


REJECTED = {
    "no-auth": None,
    "no-target": good_auth(target=None),
    "empty-revision": good_auth(target=TrialTarget("", DIGEST)),
    "padded-digest": good_auth(target=TrialTarget(REV, f" {DIGEST}")),
    "no-opt-in": good_auth(opt_in=None),
    "opt-in-off": good_auth(opt_in=OperatorOptIn(False, REV, DIGEST)),
    "opt-in-truthy": good_auth(opt_in=OperatorOptIn(1, REV, DIGEST)),
    "opt-in-other-revision": good_auth(opt_in=OperatorOptIn(True, "c" * 40, DIGEST)),
    "opt-in-other-manifest": good_auth(opt_in=OperatorOptIn(True, REV, "sha256:" + "d" * 64)),
    "no-approval": good_auth(approval=None),
    "unapproved": good_auth(approval=approval(approved=False)),
    "approval-other-revision": good_auth(approval=approval(revision="c" * 40)),
    "approval-other-manifest": good_auth(approval=approval(manifest_digest="x")),
    "caps-not-mapping": good_auth(approval=approval(provider_caps=[("claude-cloud", 5)])),
    "cap-missing": good_auth(approval=approval(provider_caps={"claude-cloud": 5})),
    "cap-unknown-provider": good_auth(approval=approval(provider_caps={"claude-cloud": 5, "cursor-cloud": 5, "other": 5})),
    "cap-none": good_auth(approval=approval(provider_caps={"claude-cloud": None, "cursor-cloud": 5})),
    "cap-bool": good_auth(approval=approval(provider_caps={"claude-cloud": True, "cursor-cloud": 5})),
    "cap-str": good_auth(approval=approval(provider_caps={"claude-cloud": "5", "cursor-cloud": 5})),
    "cap-zero": good_auth(approval=approval(provider_caps={"claude-cloud": 0, "cursor-cloud": 5})),
    "cap-nan": good_auth(approval=approval(provider_caps={"claude-cloud": float("nan"), "cursor-cloud": 5})),
    "total-missing": good_auth(approval=approval(total_cap=None)),
    "total-negative": good_auth(approval=approval(total_cap=-8)),
    "total-inf": good_auth(approval=approval(total_cap=Decimal("Infinity"))),
    "no-meter": good_auth(meter=None),
    "meter-unavailable": good_auth(meter=MeterObservation(available=False, trustworthy=True)),
    "meter-untrusted": good_auth(meter=MeterObservation(available=True, trustworthy=False)),
    "no-stop": good_auth(stop_capability=None),
    "stop-partial": good_auth(stop_capability=StopCapability(frozenset({"claude-cloud"}))),
    "stop-bare-string": good_auth(stop_capability=StopCapability("claude-cloud cursor-cloud")),
    "stop-mapping-false": good_auth(stop_capability=StopCapability({"claude-cloud": False, "cursor-cloud": False})),
    "stop-mapping-true": good_auth(stop_capability=StopCapability({"claude-cloud": True, "cursor-cloud": True})),
}


@pytest.mark.parametrize("auth", REJECTED.values(), ids=REJECTED.keys())
def test_incomplete_authorization_permits_zero_launches(auth: PreflightAuthorization | None) -> None:
    decision = validate_preflight(auth)
    assert not decision.allowed and decision.reasons and decision.budget is None
    launcher = FakeLauncher()
    result = guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=1)
    assert not result.allowed and result.arm_id is None
    assert launcher.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"provider": "other", "worst_case_cost": 1},
        {"provider": "claude-cloud", "worst_case_cost": 0},
        {"provider": "claude-cloud", "worst_case_cost": "1"},
        {"provider": "claude-cloud", "worst_case_cost": True},
        {"provider": "claude-cloud", "worst_case_cost": float("nan")},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("5.01")},
        {"provider": "claude-cloud", "worst_case_cost": 1, "provider_reserved": Decimal("4.5")},
        {"provider": "claude-cloud", "worst_case_cost": 1, "total_reserved": Decimal("7.5")},
        {"provider": "claude-cloud", "worst_case_cost": 1, "provider_reserved": -1},
        {"provider": "claude-cloud", "worst_case_cost": 1, "total_reserved": None},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("5.0000000000000000000000000001")},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("4.0000000000000000000000000001"), "total_reserved": 4},
        {"provider": "claude-cloud", "worst_case_cost": 1, "provider_reserved": Decimal("4.0000000000000000000000000001")},
        {"provider": "claude-cloud", "worst_case_cost": Decimal("1E-1000000"), "provider_reserved": 5},
    ],
)
def test_invalid_or_over_cap_upper_bound_permits_zero_launches(kwargs: dict) -> None:
    launcher = FakeLauncher()
    result = guarded_launch(good_auth(), launcher, **kwargs)
    assert not result.allowed and result.reasons
    assert launcher.calls == []


def test_upper_bound_equal_to_both_caps_launches_once() -> None:
    launcher = FakeLauncher()
    result = guarded_launch(
        good_auth(), launcher, provider="cursor-cloud", worst_case_cost=0.3, provider_reserved=Decimal("4.7"), total_reserved=Decimal("7.7")
    )
    assert result.allowed and result.arm_id == "arm-1" and result.worst_case_cost == Decimal("0.3")
    assert launcher.calls == [("cursor-cloud", Decimal("0.3"))]


def test_approved_caps_are_snapshotted_when_the_approval_is_built() -> None:
    caps = {"claude-cloud": 5, "cursor-cloud": 5}
    auth = good_auth(approval=approval(provider_caps=caps))
    launcher = FakeLauncher()
    assert guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=6).reasons == ("provider-cap-exceeded",)
    caps["claude-cloud"] = 6
    assert not guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=6).allowed
    assert launcher.calls == []


def test_confirmed_stop_providers_are_snapshotted_when_built() -> None:
    confirmed = {"claude-cloud"}
    auth = good_auth(stop_capability=StopCapability(confirmed))
    confirmed.add("cursor-cloud")
    launcher = FakeLauncher()
    assert not guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=1).allowed
    assert launcher.calls == []


def test_check_launch_budget_rejects_a_disallowed_preflight() -> None:
    result = check_launch_budget(validate_preflight(None), provider="claude-cloud", worst_case_cost=1)
    assert not result.allowed


@pytest.mark.parametrize(
    "probe_result",
    [RuntimeError("meter down"), None, MeterObservation(available=True, trustworthy=False), MeterObservation(available=False, trustworthy=True)],
)
def test_meter_probe_failure_permits_zero_launches(probe_result: object) -> None:
    launcher = FakeLauncher()
    result = guarded_launch(good_auth(), launcher, provider="claude-cloud", worst_case_cost=1, meter_probe=FakeMeterProbe(probe_result))
    assert not result.allowed
    assert launcher.calls == []


def test_fresh_meter_probe_overrides_stale_observation() -> None:
    launcher = FakeLauncher()
    auth = good_auth(meter=None)
    probe = FakeMeterProbe(MeterObservation(available=True, trustworthy=True))
    assert guarded_launch(auth, launcher, provider="claude-cloud", worst_case_cost=1, meter_probe=probe).allowed
    assert launcher.calls == [("claude-cloud", Decimal(1))]


def test_module_has_no_production_or_live_io_imports() -> None:
    tree = ast.parse(Path(limits.__file__).read_text())
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    banned = ("sqlite3", "lib.db", "subprocess", "socket", "urllib", "http", "lib.qa_runners")
    assert not [n for n in names if n.split(".")[0] in banned or n.startswith(banned)]
