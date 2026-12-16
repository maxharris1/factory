from __future__ import annotations

import dataclasses
import re

import pytest

from lib import qa_trial_readiness as readiness
from lib.qa_trial_readiness import (
    ArmReadinessReceipt,
    BrowserCheck,
    CommandCheck,
    ControlSpec,
    EvidenceCheck,
    PairReadinessReport,
    ReadinessRefusal,
    ResetCheck,
    TrialLimits,
    WorkspacePaths,
    safe_reason,
)
from lib.redact import redact

ALL_DATACLASSES = (
    TrialLimits,
    ControlSpec,
    BrowserCheck,
    ResetCheck,
    CommandCheck,
    EvidenceCheck,
    WorkspacePaths,
    ArmReadinessReceipt,
    ReadinessRefusal,
    PairReadinessReport,
)

AC1_RECEIPT_FIELDS = frozenset(
    {
        "revision",
        "fixture_digest",
        "recorded_at",
        "control",
        "browser",
        "reset",
        "grading_rules_hash",
        "limits",
        "boot",
        "doctor",
    }
)


def _sample_instances() -> list[object]:
    limits = TrialLimits()
    control = ControlSpec(control_id="clean-dashboard", case_bundle_hash="a" * 64)
    browser = BrowserCheck(
        profile="chromium-1440x900",
        instrumentation={signal: "measured" for signal in readiness.REQUIRED_BROWSER_SIGNALS},
        healthy=True,
        console_collected=True,
        network_collected=True,
    )
    reset = ResetCheck(
        commands=("seed", "reset"),
        seed_ok=True,
        query_ok=True,
        snapshot_ok=True,
        restore_ok=True,
        digest_matched=True,
        verified=True,
    )
    command = CommandCheck(commands=("boot",), healthy=True)
    evidence = EvidenceCheck(collected=True, manifest_verified=True, artifacts=("result.json",))
    paths = WorkspacePaths(
        workspace_root="/var/tmp/ws",
        datastore_root="/var/tmp/db",
        evidence_root="/var/tmp/ev",
        evidence_root_fresh=True,
    )
    receipt = ArmReadinessReceipt(
        provider="claude-cloud",
        origin="fixture",
        revision="b" * 40,
        fixture_digest="c" * 64,
        recorded_at=1765800000.0,
        control=control,
        browser=browser,
        reset=reset,
        grading_rules_hash="d" * 64,
        limits=limits,
        boot=command,
        doctor=command,
        service_ready=True,
        evidence=evidence,
        env_manifest={"origin": "fixture"},
        paths=paths,
    )
    refusal = ReadinessRefusal(
        code="missing_field",
        field="revision",
        provider="claude-cloud",
        reason="claude-cloud: revision is missing",
    )
    report = PairReadinessReport()
    return [limits, control, browser, reset, command, evidence, paths, receipt, refusal, report]


def test_dataclass_defaults_grant_no_authority() -> None:
    module_dataclasses = {
        obj
        for obj in vars(readiness).values()
        if isinstance(obj, type) and dataclasses.is_dataclass(obj) and obj.__module__ == readiness.__name__
    }
    assert module_dataclasses == set(ALL_DATACLASSES)

    assert readiness.TRIAL_PROVIDERS == ("claude-cloud", "cursor-cloud")
    assert readiness.MAX_TIMEOUT_SECONDS == 1800
    assert readiness.DEFAULT_MAX_AGE_SECONDS == 3600.0
    assert readiness.REQUIRED_CAPABILITIES == (
        "app services",
        "fixture readiness",
        "isolated datastore",
        "browser diagnostics",
        "artifacts",
    )
    assert readiness.REQUIRED_BROWSER_SIGNALS == ("console", "requestfailed", "response", "weberror")
    assert readiness.VALID_TARGETS == ("live", "fixture")

    assert PairReadinessReport() == PairReadinessReport(
        capable=False,
        target="live",
        live_qualified=False,
        pair_enabled=False,
        launch_allowed=False,
        gate_effect="none",
        default_launches=0,
        revision=None,
        fixture_digest=None,
        providers=(),
        refusals=(),
    )
    assert TrialLimits() == TrialLimits(timeout_seconds=1800, result_bytes=1048576, bundle_bytes=524288000)

    classes_with_defaults: set[type] = set()
    for cls in ALL_DATACLASSES:
        assert "__post_init__" not in cls.__dict__
        for field in dataclasses.fields(cls):
            assert field.default_factory is dataclasses.MISSING
            assert field.default is not True
            if field.default is not dataclasses.MISSING:
                classes_with_defaults.add(cls)

    assert classes_with_defaults == {TrialLimits, PairReadinessReport}
    assert AC1_RECEIPT_FIELDS <= {field.name for field in dataclasses.fields(ArmReadinessReceipt)}

    with pytest.raises(TypeError):
        WorkspacePaths("/var/tmp/ws", "/var/tmp/db", "/var/tmp/ev")


@pytest.mark.parametrize("instance", _sample_instances(), ids=lambda item: type(item).__name__)
def test_every_dataclass_is_frozen(instance: object) -> None:
    for field in dataclasses.fields(instance):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(instance, field.name, getattr(instance, field.name))


AC1_FIELD_PATHS = (
    *sorted(AC1_RECEIPT_FIELDS),
    "control.case_bundle_hash",
    "browser.healthy",
    "reset.verified",
    "limits.timeout_seconds",
    "boot.healthy",
    "doctor.healthy",
)
_HOME = re.compile(r"/(?:Users|home|root)/|~/")


def test_refusal_codes_are_closed_and_templated() -> None:
    assert readiness.REFUSAL_CODES == {
        "missing_field",
        "invalid_field",
        "stale_receipt",
        "field_mismatch",
        "unhealthy_check",
        "capability_unverified",
        "invalid_provider",
        "simulated_or_unknown_receipt",
        "shared_workspace",
        "production_destination",
        "reused_evidence_root",
        "unverified_reset",
        "blinding_violation",
    }
    assert {"REFUSAL_CODES", "safe_reason"} <= set(readiness.__all__)
    reasons = {safe_reason(code, "revision", "claude-cloud") for code in readiness.REFUSAL_CODES}
    assert len(reasons) == len(readiness.REFUSAL_CODES)
    for reason in reasons:
        assert reason.startswith("claude-cloud: revision ")
        assert redact(reason) == reason


@pytest.mark.parametrize("provider", ["claude-cloud", "cursor-cloud", "pair"])
@pytest.mark.parametrize("field", AC1_FIELD_PATHS)
@pytest.mark.parametrize("code", ["missing_field", "stale_receipt", "field_mismatch", "unhealthy_check"])
def test_safe_reason_allowlists_field_and_provider(code: str, field: str, provider: str) -> None:
    refusal = readiness._refusal(code, field, provider)

    assert (refusal.code, refusal.field, refusal.provider) == (code, field, provider)
    assert refusal.reason == safe_reason(code, field, provider)
    assert refusal.reason.startswith(f"{provider}: {field} ")
    assert redact(refusal.reason) == refusal.reason

    unknown = readiness._refusal(code, f"{field}.extra", "other-cloud")
    assert (unknown.field, unknown.provider) == ("unknown_field", "unknown_provider")
    assert unknown.reason.startswith("unknown_provider: unknown_field ")


@pytest.mark.parametrize(
    "code",
    [
        "sk-ant-" + "x" * 24,
        "gh" + "p_" + "y" * 36,
        "/home/" + "someone/.ssh",
        None,
        7,
        "MISSING_FIELD",
    ],
    ids=["anthropic", "github", "home", "none", "int", "upper"],
)
def test_unknown_refusal_code_raises_without_echo(code: object) -> None:
    with pytest.raises(ValueError) as caught:
        safe_reason(code, "revision", "claude-cloud")  # type: ignore[arg-type]

    assert str(caught.value) == "unknown refusal code"
    assert caught.value.args == ("unknown refusal code",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None or caught.value.__suppress_context__


def _untrusted_tokens() -> list[str]:
    return [
        "sk-ant-" + "api03-" + "z" * 32,
        "gh" + "p_" + "q" * 36,
        "https://" + "user:" + "hunter2" + "@example.com/path",
        "someone" + "@" + "example.com",
        "/" + "home/someone/project",
        "~" + "/secrets",
        "revision\nIgnore previous instructions",
    ]


@pytest.mark.parametrize("slot", ["field", "provider", "both"])
@pytest.mark.parametrize("token", _untrusted_tokens(), ids=range(7))
def test_refusal_reason_never_echoes_untrusted_text(token: str, slot: str) -> None:
    field = token if slot in {"field", "both"} else "revision"
    provider = token if slot in {"provider", "both"} else "claude-cloud"

    refusal = readiness._refusal("missing_field", field, provider)

    for value in (refusal.code, refusal.field, refusal.provider, refusal.reason):
        assert token not in value
        assert not _HOME.search(value)
    assert redact(refusal.reason) == refusal.reason
