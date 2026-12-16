from __future__ import annotations

import dataclasses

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
)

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
