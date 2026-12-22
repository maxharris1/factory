from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import math
import os
import re
import socket
import urllib.request
from collections import defaultdict
from dataclasses import replace
from collections.abc import Mapping
from importlib.util import resolve_name
from operator import attrgetter
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from lib import qa_fixture_db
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
from lib.qa_trial_limits import CLEAN_PAIR, MAX_BUNDLE_BYTES, MAX_RESULT_BYTES, NEON_PAIR, TrialPair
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

FIXTURE_NOW = 1765800000.0
ABSENT = object()


def manifest(provider: str, **changes: object) -> dict[str, object]:
    receipt: dict[str, object] = {
        "origin": "fixture",
        "runner": provider,
        "complete": True,
        "parity": True,
        "capabilities": {name: "measured" for name in readiness.REQUIRED_CAPABILITIES},
        "untestable": {},
        "missing_optional": {},
    }
    receipt.update(changes)
    return {key: value for key, value in receipt.items() if value is not ABSENT}


def fixture_receipt(provider: str = "claude-cloud", **changes) -> ArmReadinessReceipt:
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
    paths = WorkspacePaths(
        workspace_root=f"/var/tmp/{provider}/ws",
        datastore_root=f"/var/tmp/{provider}/db",
        evidence_root=f"/var/tmp/{provider}/ev",
        evidence_root_fresh=True,
    )
    receipt = ArmReadinessReceipt(
        provider=provider,
        origin="fixture",
        revision="b" * 40,
        fixture_digest="c" * 64,
        recorded_at=FIXTURE_NOW - 60,
        control=ControlSpec(control_id="clean-dashboard", case_bundle_hash="a" * 64),
        browser=browser,
        reset=reset,
        grading_rules_hash="d" * 64,
        limits=TrialLimits(),
        boot=CommandCheck(commands=("boot",), healthy=True),
        doctor=CommandCheck(commands=("doctor",), healthy=True),
        service_ready=True,
        evidence=EvidenceCheck(collected=True, manifest_verified=True, artifacts=("result.json",)),
        env_manifest=manifest(provider),
        paths=paths,
    )
    return replace(receipt, **changes)


def fixture_pair(**changes) -> dict[str, ArmReadinessReceipt]:
    return {provider: fixture_receipt(provider, **changes) for provider in readiness.TRIAL_PROVIDERS}


def _sample_instances() -> list[object]:
    receipt = fixture_receipt()
    refusal = ReadinessRefusal(
        code="missing_field",
        field="revision",
        provider="claude-cloud",
        reason="claude-cloud: revision is missing",
    )
    return [
        receipt.limits,
        receipt.control,
        receipt.browser,
        receipt.reset,
        receipt.boot,
        receipt.evidence,
        receipt.paths,
        receipt,
        refusal,
        PairReadinessReport(),
    ]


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
        pair="claude-cursor-clean-v1",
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


@pytest.mark.parametrize("code", sorted(readiness.REFUSAL_CODES))
@pytest.mark.parametrize("slot", ["field", "provider", "both"])
@pytest.mark.parametrize("token", _untrusted_tokens(), ids=range(7))
def test_refusal_reason_never_echoes_untrusted_text(token: str, slot: str, code: str) -> None:
    field = token if slot in {"field", "both"} else "revision"
    provider = token if slot in {"provider", "both"} else "claude-cloud"

    refusal = readiness._refusal(code, field, provider)

    for value in (refusal.code, refusal.field, refusal.provider, refusal.reason):
        assert token not in value
        assert not _HOME.search(value)
    assert redact(refusal.reason) == refusal.reason


HEX_FIELDS = {"revision": 40, "fixture_digest": 64, "control.case_bundle_hash": 64, "grading_rules_hash": 64}
HEALTH_FLAGS = (
    "browser.healthy",
    "browser.console_collected",
    "browser.network_collected",
    "reset.seed_ok",
    "reset.query_ok",
    "reset.snapshot_ok",
    "reset.restore_ok",
    "reset.digest_matched",
    "reset.verified",
    "boot.healthy",
    "doctor.healthy",
    "evidence.collected",
    "evidence.manifest_verified",
    "service_ready",
)
SHARED_FIELDS = sorted(AC1_RECEIPT_FIELDS - {"recorded_at"})


def assert_refusal(result: ReadinessRefusal | None, code: str, field: str, provider: str) -> None:
    assert result == ReadinessRefusal(code, field, provider, safe_reason(code, field, provider))
    assert redact(result.reason) == result.reason


def test_fixture_pair_passes_every_scalar_helper() -> None:
    pair = fixture_pair()
    assert tuple(pair) == readiness.TRIAL_PROVIDERS
    for root in ("workspace_root", "datastore_root", "evidence_root"):
        assert len({getattr(arm.paths, root) for arm in pair.values()}) == len(pair)
    for provider, arm in pair.items():
        assert arm.provider == provider
        assert arm.origin == arm.env_manifest["origin"] == "fixture"
        assert readiness._text(arm.control.control_id)
        assert readiness._text(arm.browser.profile)
        for items in (arm.reset.commands, arm.boot.commands, arm.doctor.commands, arm.evidence.artifacts):
            assert readiness._texts(items)
        for field, length in HEX_FIELDS.items():
            assert readiness._check_present_hex(attrgetter(field)(arm), field, provider, length) is None
        for field in HEALTH_FLAGS:
            assert readiness._check_true(attrgetter(field)(arm), field, provider) is None
        assert readiness._check_limits(arm.limits, provider) is None
        assert readiness._check_fresh(arm.recorded_at, FIXTURE_NOW, readiness.DEFAULT_MAX_AGE_SECONDS, provider) is None
    for field in SHARED_FIELDS:
        assert readiness._check_same(field, {p: getattr(arm, field) for p, arm in pair.items()}) is None


@pytest.mark.parametrize(
    "recorded_at, code",
    [
        (FIXTURE_NOW, None),
        (FIXTURE_NOW - readiness.DEFAULT_MAX_AGE_SECONDS, None),
        (FIXTURE_NOW - readiness.DEFAULT_MAX_AGE_SECONDS - 1e-6, "stale_receipt"),
        (FIXTURE_NOW + 1e-6, "invalid_field"),
        (None, "missing_field"),
        *[(value, "invalid_field") for value in (math.nan, math.inf, -math.inf, True, "1765800000", 10**400)],
    ],
)
def test_freshness_boundaries(recorded_at, code) -> None:
    arm = fixture_receipt(recorded_at=recorded_at)
    result = readiness._check_fresh(arm.recorded_at, FIXTURE_NOW, readiness.DEFAULT_MAX_AGE_SECONDS, arm.provider)
    if code is None:
        assert result is None
    else:
        assert_refusal(result, code, "recorded_at", arm.provider)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, True, None, "60"])
def test_invalid_freshness_inputs_refuse_for_pair(bad) -> None:
    arm = fixture_receipt()
    check = readiness._check_fresh
    assert_refusal(check(arm.recorded_at, bad, 60, arm.provider), "invalid_field", "now", "pair")
    assert_refusal(check(arm.recorded_at, FIXTURE_NOW, bad, arm.provider), "invalid_field", "max_age_seconds", "pair")


def test_zero_age_requires_current_receipt() -> None:
    arm = fixture_receipt()
    assert readiness._check_fresh(FIXTURE_NOW, FIXTURE_NOW, 0, arm.provider) is None
    stale = readiness._check_fresh(arm.recorded_at, FIXTURE_NOW, 0, arm.provider)
    assert_refusal(stale, "stale_receipt", "recorded_at", arm.provider)
    result = readiness._check_fresh(arm.recorded_at, FIXTURE_NOW, -1, arm.provider)
    assert_refusal(result, "invalid_field", "max_age_seconds", "pair")


@pytest.mark.parametrize("field", HEALTH_FLAGS)
@pytest.mark.parametrize("value, code", [(False, "unhealthy_check"), (None, "missing_field")])
def test_each_health_flag_refuses_unhealthy(field, value, code) -> None:
    for provider in fixture_pair():
        assert_refusal(readiness._check_true(value, field, provider), code, field, provider)


@pytest.mark.parametrize(
    "predicate, values",
    [
        (readiness._strict_int, (True, 1.0, "1")),
        (readiness._finite, (True, math.nan, math.inf, "1.0", None, 10**400)),
        (readiness._text, ("", "  ", None, 1)),
        (readiness._texts, ((), ("",), ("ok", " "), ["ok"], "ok")),
    ],
)
def test_scalar_guards_reject_lookalikes(predicate, values) -> None:
    for value in values:
        assert not predicate(value)


@pytest.mark.parametrize("field, length", HEX_FIELDS.items())
def test_hex_requires_present_lowercase_digest(field, length) -> None:
    provider = fixture_receipt().provider
    missing = readiness._check_present_hex(None, field, provider, length)
    assert_refusal(missing, "missing_field", field, provider)
    wrong_length = "b" * (64 if length == 40 else 40)
    for value in ("", "A" * length, "a" * (length - 1), "g" * length, b"a" * length, "a" * length + "\n", wrong_length):
        result = readiness._check_present_hex(value, field, provider, length)
        assert_refusal(result, "invalid_field", field, provider)


@pytest.mark.parametrize("value", [1, 1.0, "true"])
def test_health_requires_boolean(value) -> None:
    provider = fixture_receipt().provider
    result = readiness._check_true(value, "service_ready", provider)
    assert_refusal(result, "invalid_field", "service_ready", provider)


def test_limits_require_bounded_positive_integers() -> None:
    arm = fixture_receipt()
    assert_refusal(readiness._check_limits(None, arm.provider), "missing_field", "limits", arm.provider)
    assert_refusal(readiness._check_limits({}, arm.provider), "invalid_field", "limits", arm.provider)
    first = readiness._check_limits(TrialLimits(0, 0, 0), arm.provider)
    assert_refusal(first, "invalid_field", "limits.timeout_seconds", arm.provider)
    for name, cap in dataclasses.asdict(arm.limits).items():
        assert readiness._check_limits(replace(arm.limits, **{name: 1}), arm.provider) is None
        for value in (0, -1, cap + 1, 1800.0, True, None):
            result = readiness._check_limits(replace(arm.limits, **{name: value}), arm.provider)
            assert_refusal(result, "invalid_field", f"limits.{name}", arm.provider)


@pytest.mark.parametrize("left, right", [(True, 1), (1800, 1800.0)])
def test_shared_values_require_matching_types(left, right) -> None:
    result = readiness._check_same("limits.timeout_seconds", {"claude-cloud": left, "cursor-cloud": right})
    assert_refusal(result, "field_mismatch", "limits.timeout_seconds", "pair")


PROVIDERS = readiness.TRIAL_PROVIDERS
CLAUDE, CURSOR = PROVIDERS
SIMULATED = "simulated_or_unknown_receipt"
UNKNOWN = "unknown_provider"
DOCKER = "local-docker"


def assert_no_authority(report: PairReadinessReport) -> None:
    assert report.pair_enabled is False
    assert report.launch_allowed is False
    assert report.gate_effect == "none"
    assert report.default_launches == 0


def check(receipts, **kwargs) -> PairReadinessReport:
    kwargs.setdefault("now", FIXTURE_NOW)
    report = readiness.check_pair_readiness(receipts, **kwargs)
    assert_no_authority(report)
    for refusal in report.refusals:
        assert refusal == readiness._refusal(refusal.code, refusal.field, refusal.provider)
    return report


def refusal(code: str, field: str, provider: str) -> ReadinessRefusal:
    return ReadinessRefusal(code, field, provider, safe_reason(code, field, provider))


def live_receipt(provider: str, **changes) -> ArmReadinessReceipt:
    changes = {"origin": "live", "env_manifest": manifest(provider, origin="dispatched"), **changes}
    return fixture_receipt(provider, **changes)


@pytest.mark.parametrize(
    "form",
    [
        lambda pair: pair,
        lambda pair: list(pair.values()),
        lambda pair: tuple(pair.values()),
        lambda pair: list(reversed(pair.values())),
        lambda pair: dict(reversed(pair.items())),
    ],
    ids=["mapping", "list", "tuple", "reversed-list", "reversed-mapping"],
)
def test_fixture_pair_passes_in_both_forms(form) -> None:
    report = check(form(fixture_pair()), target="fixture")

    assert report == PairReadinessReport(
        capable=True,
        target="fixture",
        live_qualified=False,
        revision="b" * 40,
        fixture_digest="c" * 64,
        providers=PROVIDERS,
        refusals=(),
    )
    assert "check_pair_readiness" in readiness.__all__


def test_rehearsal_manifest_passes_fixture_target() -> None:
    pair = {p: fixture_receipt(p, env_manifest=manifest(p, origin="rehearsal")) for p in PROVIDERS}
    report = check(pair, target="fixture")
    assert report.capable is True


def test_live_pair_qualifies_without_authority() -> None:
    report = check([live_receipt(p) for p in PROVIDERS])
    assert (report.capable, report.target, report.live_qualified) == (True, "live", True)
    assert report.refusals == ()


def test_default_target_refuses_fixture_pair() -> None:
    report = check(fixture_pair())

    assert (report.capable, report.target, report.live_qualified) == (False, "live", False)
    assert (report.revision, report.fixture_digest) == (None, None)
    assert report.providers == PROVIDERS
    assert report.refusals == tuple(
        refusal(SIMULATED, field, p) for p in PROVIDERS for field in ("origin", "env_manifest.origin")
    )


UNTRUSTED_ORIGINS = ("simulated", "synthetic", "rehearsal", "fixture", "unknown", "")
UNTRUSTED_ORIGIN_CASES = [
    *(
        pytest.param(lambda p, o=origin: {"origin": o}, SIMULATED, "origin", id=f"origin-{origin or 'empty'}")
        for origin in UNTRUSTED_ORIGINS
    ),
    pytest.param(lambda p: {"origin": None}, "missing_field", "origin", id="origin-none"),
    *(
        pytest.param(
            lambda p, o=origin: {"env_manifest": manifest(p, origin=o)},
            SIMULATED,
            "env_manifest.origin",
            id=f"manifest-{origin or 'empty'}",
        )
        for origin in UNTRUSTED_ORIGINS
    ),
    pytest.param(
        lambda p: {"env_manifest": manifest(p, origin=ABSENT)},
        "missing_field",
        "env_manifest.origin",
        id="manifest-absent",
    ),
    pytest.param(
        lambda p: {"env_manifest": manifest(p, origin=None)},
        "missing_field",
        "env_manifest.origin",
        id="manifest-none",
    ),
]


@pytest.mark.parametrize("changes, code, field", UNTRUSTED_ORIGIN_CASES)
def test_live_target_refuses_untrusted_origins(changes, code, field) -> None:
    report = check([live_receipt(p, **changes(p)) for p in PROVIDERS], target="live")

    assert (report.capable, report.live_qualified) == (False, False)
    assert (report.revision, report.fixture_digest) == (None, None)
    assert report.providers == PROVIDERS
    assert report.refusals == tuple(refusal(code, field, p) for p in PROVIDERS)


@pytest.mark.parametrize(
    "target, changes, expected",
    [
        (
            "live",
            {"origin": "live", "env_manifest": manifest(CURSOR, origin="rehearsal")},
            [(SIMULATED, "env_manifest.origin")],
        ),
        (
            "live",
            {"origin": "live", "env_manifest": manifest(CURSOR, origin="fixture")},
            [(SIMULATED, "env_manifest.origin")],
        ),
        (
            "live",
            {"origin": "live", "env_manifest": manifest(CURSOR, origin="other")},
            [(SIMULATED, "env_manifest.origin")],
        ),
        (
            "live",
            {"origin": "live", "env_manifest": manifest(CURSOR, origin=["dispatched"])},
            [(SIMULATED, "env_manifest.origin")],
        ),
        ("live", {"origin": "rehearsal"}, [(SIMULATED, "origin")]),
        ("live", {"origin": "other"}, [(SIMULATED, "origin")]),
        ("live", {"origin": ["live"]}, [(SIMULATED, "origin")]),
        ("live", {"origin": 1}, [(SIMULATED, "origin")]),
        ("live", {"origin": None}, [("missing_field", "origin")]),
        ("live", {"env_manifest": None}, [("missing_field", "env_manifest")]),
        ("live", {"env_manifest": [("origin", "dispatched")]}, [("invalid_field", "env_manifest")]),
        ("live", {"env_manifest": manifest(CURSOR, origin=ABSENT)}, [("missing_field", "env_manifest.origin")]),
        ("live", {"env_manifest": manifest(CURSOR, origin=None)}, [("missing_field", "env_manifest.origin")]),
        ("fixture", {"origin": "live"}, [("invalid_field", "origin")]),
        ("fixture", {"origin": "rehearsal"}, [(SIMULATED, "origin")]),
        ("fixture", {"env_manifest": manifest(CURSOR, origin="dispatched")}, [(SIMULATED, "env_manifest.origin")]),
    ],
)
def test_origin_gate_refuses(target, changes, expected) -> None:
    clean = fixture_receipt(CLAUDE) if target == "fixture" else live_receipt(CLAUDE)
    changed = (fixture_receipt if target == "fixture" else live_receipt)(CURSOR, **changes)

    report = check({CLAUDE: clean, CURSOR: changed}, target=target)

    assert (report.capable, report.live_qualified, report.revision) == (False, False, None)
    assert report.refusals == tuple(refusal(code, field, CURSOR) for code, field in expected)


@pytest.mark.parametrize("max_age", [readiness.DEFAULT_MAX_AGE_SECONDS, 0])
@pytest.mark.parametrize(
    "recorded_at, code",
    [
        (lambda age: FIXTURE_NOW - age, None),
        (lambda age: FIXTURE_NOW - age - 1e-6, "stale_receipt"),
        (lambda age: FIXTURE_NOW, None),
        (lambda age: FIXTURE_NOW + 1e-6, "invalid_field"),
        *[(lambda age, v=v: v, "invalid_field") for v in (math.nan, math.inf, -math.inf, True, "1765800000", 10**400)],
        (lambda age: None, "missing_field"),
    ],
    ids=["boundary", "past-boundary", "now", "future", "nan", "inf", "-inf", "bool", "str", "huge-int", "none"],
)
def test_pair_freshness_boundaries(max_age, recorded_at, code) -> None:
    pair = fixture_pair(recorded_at=FIXTURE_NOW)
    pair[CURSOR] = fixture_receipt(CURSOR, recorded_at=recorded_at(max_age))

    report = check(pair, target="fixture", max_age_seconds=max_age)

    assert report.capable is (code is None)
    expected = () if code is None else (refusal(code, "recorded_at", CURSOR),)
    assert report.refusals == expected


@pytest.mark.parametrize(
    "name, value",
    [
        *[("target", v) for v in ("rehearsal", "LIVE", None, 1, ["live"])],
        *[("now", v) for v in (math.nan, math.inf, True, 0, -1, "1", None)],
        *[("max_age_seconds", v) for v in (-1, math.nan, math.inf, True, "60", None)],
        *[
            ("expected_providers", v)
            for v in (
                list(PROVIDERS),
                CLAUDE,
                (CLAUDE,),
                (CLAUDE, CLAUDE),
                (CLAUDE, "local-docker"),
                (),
                (*PROVIDERS, CLAUDE),
                ([CLAUDE], CURSOR),
            )
        ],
    ],
)
def test_top_level_inputs_refuse(name, value) -> None:
    kwargs = {"target": "fixture", name: value}

    report = check(fixture_pair(), **kwargs)

    assert report == PairReadinessReport(
        target="live" if name == "target" else "fixture",
        refusals=(refusal("invalid_field", name, "pair"),),
    )


def test_expected_providers_order_sets_report_order() -> None:
    report = check(fixture_pair(), target="fixture", expected_providers=(CURSOR, CLAUDE))
    assert (report.capable, report.providers) == (True, (CURSOR, CLAUDE))


@pytest.mark.parametrize(
    "receipts, expected",
    [
        ({**fixture_pair(), DOCKER: fixture_receipt(DOCKER)}, [("invalid_provider", "receipts", DOCKER)]),
        ({**fixture_pair(), "other-cloud": fixture_receipt(CLAUDE)}, [("invalid_provider", "receipts", UNKNOWN)]),
        ({**fixture_pair(), 7: None}, [("invalid_provider", "receipts", UNKNOWN)]),
        ({CLAUDE: fixture_receipt(CLAUDE), CURSOR: None}, [("missing_field", "receipts", CURSOR)]),
        ({CLAUDE: fixture_receipt(CLAUDE), CURSOR: {"provider": CURSOR}}, [("invalid_field", "receipts", CURSOR)]),
        ({CLAUDE: fixture_receipt(CLAUDE), CURSOR: fixture_receipt(CLAUDE)},
         [("invalid_provider", "provider", CURSOR)]),
        ({CLAUDE: fixture_receipt(CLAUDE)}, [("missing_field", "receipts", CURSOR)]),
        ({}, [("missing_field", "receipts", CLAUDE), ("missing_field", "receipts", CURSOR)]),
        ([*fixture_pair().values(), fixture_receipt(CURSOR)], [("invalid_field", "receipts", CURSOR)]),
        ([*fixture_pair().values(), {"provider": CURSOR}], [("invalid_field", "receipts", "pair")]),
        ([*fixture_pair().values(), None], [("invalid_field", "receipts", "pair")]),
        ([*fixture_pair().values(), fixture_receipt(DOCKER)], [("invalid_provider", "provider", DOCKER)]),
        ([*fixture_pair().values(), fixture_receipt(["x"])], [("invalid_provider", "provider", UNKNOWN)]),
        ([fixture_receipt(CLAUDE)], [("missing_field", "receipts", CURSOR)]),
        ([], [("missing_field", "receipts", CLAUDE), ("missing_field", "receipts", CURSOR)]),
        *[(value, [("invalid_field", "receipts", "pair")]) for value in ("receipts", b"receipts", None, 7, {CLAUDE})],
    ],
    ids=lambda value: type(value).__name__,
)
def test_provider_binding_refuses(receipts, expected) -> None:
    report = check(receipts, target="fixture")

    assert (report.capable, report.revision, report.fixture_digest) == (False, None, None)
    assert report.refusals == tuple(refusal(*item) for item in expected)


def test_duplicate_does_not_replace_first_binding() -> None:
    stale = fixture_receipt(CURSOR, recorded_at=FIXTURE_NOW - 10**6)
    report = check([*fixture_pair().values(), stale], target="fixture")

    assert report.providers == PROVIDERS
    assert report.refusals == (refusal("invalid_field", "receipts", CURSOR),)


class _RepeatedItems(Mapping):
    def __init__(self, items):
        self._items = items

    def __getitem__(self, key):
        return dict(self._items)[key]

    def __iter__(self):
        return (key for key, _ in self._items)

    def __len__(self):
        return len(self._items)

    def items(self):
        return list(self._items)


@pytest.mark.parametrize(
    "duplicate",
    [
        fixture_receipt(CURSOR, recorded_at=FIXTURE_NOW - 10**6),
        fixture_receipt(CURSOR),
        None,
    ],
    ids=["stale", "fresh", "none"],
)
def test_mapping_duplicate_provider_refuses_and_keeps_first_binding(duplicate) -> None:
    receipts = _RepeatedItems([*fixture_pair().items(), (CURSOR, duplicate)])

    report = check(receipts, target="fixture")

    assert (report.capable, report.providers) == (False, PROVIDERS)
    assert report.refusals == (refusal("invalid_field", "receipts", CURSOR),)


def test_mapping_duplicate_after_refused_first_still_refuses() -> None:
    receipts = _RepeatedItems([(CLAUDE, fixture_receipt(CLAUDE)), (CURSOR, None), (CURSOR, fixture_receipt(CURSOR))])

    report = check(receipts, target="fixture")

    assert report.capable is False
    assert report.refusals == (
        refusal("missing_field", "receipts", CURSOR),
        refusal("invalid_field", "receipts", CURSOR),
    )


@pytest.mark.parametrize(
    "field, value, code, refused_field",
    [
        *[
            (name, value, code, name)
            for name, length in (("revision", 40), ("fixture_digest", 64), ("grading_rules_hash", 64))
            for value, code in (
                (None, "missing_field"),
                ("A" * length, "invalid_field"),
                ("a" * (length - 1), "invalid_field"),
                ("g" * length, "invalid_field"),
                ("a" * length + "\n", "invalid_field"),
                (123, "invalid_field"),
            )
        ],
        ("limits", None, "missing_field", "limits"),
        ("limits", {}, "invalid_field", "limits"),
        ("limits", TrialLimits(readiness.MAX_TIMEOUT_SECONDS + 1), "invalid_field", "limits.timeout_seconds"),
        ("limits", TrialLimits(timeout_seconds=0), "invalid_field", "limits.timeout_seconds"),
        *[
            ("limits", TrialLimits(**{name: value}), "invalid_field", f"limits.{name}")
            for name, cap in (("result_bytes", MAX_RESULT_BYTES), ("bundle_bytes", MAX_BUNDLE_BYTES))
            for value in (cap + 1, float(cap), True)
        ],
        ("service_ready", False, "unhealthy_check", "service_ready"),
        ("service_ready", None, "missing_field", "service_ready"),
        ("service_ready", 1, "invalid_field", "service_ready"),
    ],
)
def test_pair_arm_field_refuses(field, value, code, refused_field) -> None:
    pair = fixture_pair()
    pair[CURSOR] = fixture_receipt(CURSOR, **{field: value})

    report = check(pair, target="fixture")

    assert (report.capable, report.revision, report.fixture_digest) == (False, None, None)
    assert report.refusals == (refusal(code, refused_field, CURSOR),)


def test_unshared_revision_refuses_pair() -> None:
    pair = fixture_pair()
    pair[CURSOR] = fixture_receipt(CURSOR, revision="e" * 40)

    report = check(pair, target="fixture")

    assert report.capable is False
    assert (report.revision, report.fixture_digest) == (None, None)
    assert report.refusals == (refusal("field_mismatch", "revision", "pair"),)


def _with_manifest(provider: str, **changes: object) -> ArmReadinessReceipt:
    return fixture_receipt(provider, env_manifest=manifest(provider, **changes))


def _cross_arm_change(field: str) -> ArmReadinessReceipt:
    arm = fixture_receipt(CURSOR)
    changes = {
        "revision": "e" * 40,
        "fixture_digest": "f" * 64,
        "control": replace(arm.control, control_id="other"),
        "browser": replace(arm.browser, profile="other"),
        "reset": replace(arm.reset, commands=("other",)),
        "grading_rules_hash": "a" * 64,
        "limits": replace(arm.limits, timeout_seconds=1),
        "boot": replace(arm.boot, commands=("other",)),
        "doctor": replace(arm.doctor, commands=("other",)),
    }
    if field in changes:
        return replace(arm, **{field: changes[field]})
    key = field.removeprefix("env_manifest.")
    manifest_changes = {
        "complete": False,
        "parity": False,
        "capabilities": {**manifest(CURSOR)["capabilities"], "extra probe": "measured"},
        "untestable": {"login": {readiness.REQUIRED_CAPABILITIES[0]: "unavailable"}},
        "missing_optional": {"pageerror": "unavailable"},
    }
    return _with_manifest(CURSOR, **{key: manifest_changes[key]})


NEVER_VALID_ALONE = {
    "env_manifest.complete": ("unhealthy_check", "env_manifest.complete"),
    "env_manifest.parity": ("unhealthy_check", "env_manifest.parity"),
    "env_manifest.untestable": ("capability_unverified", "env_manifest.untestable"),
}


def test_cross_arm_fields_cover_every_shared_section_and_comparable_key() -> None:
    assert readiness._CROSS_ARM_FIELDS == (
        "revision",
        "fixture_digest",
        "control",
        "browser",
        "reset",
        "grading_rules_hash",
        "limits",
        "boot",
        "doctor",
        *(f"env_manifest.{key}" for key in readiness.COMPARABLE_RECEIPT_KEYS),
    )


@pytest.mark.parametrize("field", readiness._CROSS_ARM_FIELDS)
def test_each_shared_field_mismatch_refuses(field: str) -> None:
    pair = fixture_pair()
    pair[CURSOR] = _cross_arm_change(field)

    report = check(pair, target="fixture")

    assert (report.capable, report.live_qualified, report.revision, report.fixture_digest) == (
        False,
        False,
        None,
        None,
    )
    if field in NEVER_VALID_ALONE:
        assert report.refusals == (refusal(*NEVER_VALID_ALONE[field], CURSOR),)
    else:
        assert report.refusals == (refusal("field_mismatch", field, "pair"),)


def test_cross_arm_mismatch_reports_beside_unrelated_arm_refusal() -> None:
    pair = fixture_pair()
    arm = pair[CURSOR]
    pair[CURSOR] = replace(arm, revision="e" * 40, browser=replace(arm.browser, healthy=False))

    report = check(pair, target="fixture")

    assert report.refusals == (
        refusal("unhealthy_check", "browser.healthy", CURSOR),
        refusal("field_mismatch", "revision", "pair"),
    )

    one_arm = check({CLAUDE: fixture_receipt(CLAUDE, revision="e" * 40)}, target="fixture")
    assert one_arm.refusals == (refusal("missing_field", "receipts", CURSOR),)


def test_matching_extra_capability_on_both_arms_passes() -> None:
    extra = {**manifest(CLAUDE)["capabilities"], "extra probe": "measured"}
    pair = {p: _with_manifest(p, capabilities=extra, missing_optional={"pageerror": "unavailable"}) for p in PROVIDERS}

    report = check(pair, target="fixture")

    assert (report.capable, report.refusals) == (True, ())


ENV_MANIFEST_BAD_TYPES = ([], "x", 1)


@pytest.mark.parametrize(
    "key, value, code",
    [
        *[("runner", value, "missing_field") for value in (ABSENT, None)],
        *[("runner", value, "invalid_provider") for value in (CLAUDE, DOCKER, "other-cloud", 1, [CURSOR])],
        *[
            (key, value, code)
            for key in ("complete", "parity")
            for value, code in (
                (ABSENT, "missing_field"),
                (None, "missing_field"),
                (False, "unhealthy_check"),
                (1, "invalid_field"),
                ("true", "invalid_field"),
                ([], "invalid_field"),
            )
        ],
        *[
            (key, value, code)
            for key in ("capabilities", "untestable", "missing_optional")
            for value, code in (
                (ABSENT, "missing_field"),
                (None, "missing_field"),
                *((bad, "invalid_field") for bad in ENV_MANIFEST_BAD_TYPES),
            )
        ],
        ("capabilities", {}, "capability_unverified"),
        *[
            (
                "capabilities",
                {name: "measured" for name in readiness.REQUIRED_CAPABILITIES if name != dropped},
                "capability_unverified",
            )
            for dropped in readiness.REQUIRED_CAPABILITIES
        ],
        *[
            ("capabilities", {**manifest(CURSOR)["capabilities"], name: status}, "capability_unverified")
            for name in readiness.REQUIRED_CAPABILITIES
            for status in ("unverified", "unavailable", "inapplicable", "MEASURED", True)
        ],
        ("untestable", {"login": {readiness.BROWSER: "unavailable"}}, "capability_unverified"),
        ("untestable", {"login": {}}, "capability_unverified"),
    ],
)
def test_env_manifest_field_refuses(key: str, value: object, code: str) -> None:
    pair = fixture_pair()
    pair[CURSOR] = _with_manifest(CURSOR, **{key: value})

    report = check(pair, target="fixture")

    assert (report.capable, report.live_qualified, report.revision, report.fixture_digest) == (
        False,
        False,
        None,
        None,
    )
    assert report.refusals == (refusal(code, f"env_manifest.{key}", CURSOR),)


@pytest.mark.parametrize("token", _untrusted_tokens(), ids=range(7))
def test_pair_reasons_scrub_untrusted_text(token: str) -> None:
    cases = [
        {**fixture_pair(), token: fixture_receipt(CLAUDE)},
        [*fixture_pair().values(), fixture_receipt(token)],
        {CLAUDE: fixture_receipt(CLAUDE), CURSOR: fixture_receipt(token)},
        fixture_pair(origin=token),
        {p: _with_manifest(p, origin=token) for p in PROVIDERS},
        fixture_pair(revision=token),
        *(
            {CLAUDE: fixture_receipt(CLAUDE), CURSOR: _with_manifest(CURSOR, **change)}
            for change in (
                {"runner": token},
                {"complete": token},
                {"capabilities": {token: "measured"}},
                {"untestable": {token: {}}},
                {"missing_optional": {token: "x"}},
            )
        ),
        {
            CLAUDE: fixture_receipt(CLAUDE),
            CURSOR: fixture_receipt(CURSOR, control=ControlSpec(control_id=token, case_bundle_hash="a" * 64)),
        },
    ]
    for receipts in cases:
        report = check(receipts, target="fixture")
        assert report.refusals
        for item in report.refusals:
            for value in (item.code, item.field, item.provider, item.reason):
                assert token not in value
                assert not _HOME.search(value)
            assert redact(item.reason) == item.reason


NESTED_OBJECT_FIELDS = ("control", "browser", "reset", "boot", "doctor", "evidence", "paths")
NESTED_TEXT_FIELDS = (
    "control.control_id",
    "browser.profile",
    "paths.workspace_root",
    "paths.datastore_root",
    "paths.evidence_root",
)
NESTED_TUPLE_FIELDS = ("reset.commands", "boot.commands", "doctor.commands", "evidence.artifacts")
NESTED_HEALTH_FLAGS = (*(field for field in HEALTH_FLAGS if "." in field), "paths.evidence_root_fresh")


def _replace_nested(arm: ArmReadinessReceipt, path: str, value: object) -> ArmReadinessReceipt:
    parent, child = path.split(".")
    return replace(arm, **{parent: replace(getattr(arm, parent), **{child: value})})


def _measured_signals(**overrides: object) -> dict[str, object]:
    return {**{signal: "measured" for signal in readiness.REQUIRED_BROWSER_SIGNALS}, **overrides}


@pytest.mark.parametrize("field", NESTED_OBJECT_FIELDS)
@pytest.mark.parametrize(
    "value, code",
    [(None, "missing_field"), ({}, "invalid_field"), ("bad", "invalid_field")],
    ids=["none", "dict", "str"],
)
def test_nested_object_presence_and_type_refuses(field: str, value: object, code: str) -> None:
    pair = fixture_pair()
    pair[CURSOR] = fixture_receipt(CURSOR, **{field: value})

    report = check(pair, target="fixture")

    assert (report.capable, report.live_qualified, report.revision, report.fixture_digest) == (
        False,
        False,
        None,
        None,
    )
    assert report.refusals == (refusal(code, field, CURSOR),)


@pytest.mark.parametrize(
    "field, value, code",
    [
        ("control.case_bundle_hash", None, "missing_field"),
        *[
            ("control.case_bundle_hash", value, "invalid_field")
            for value in ("A" * 64, "a" * 63, "g" * 64, "a" * 64 + "\n", 123)
        ],
        *[
            (field, value, code)
            for field in NESTED_TEXT_FIELDS
            for value, code in (
                (None, "missing_field"),
                ("", "invalid_field"),
                ("  ", "invalid_field"),
                (123, "invalid_field"),
            )
        ],
        *[
            (field, value, code)
            for field in NESTED_TUPLE_FIELDS
            for value, code in (
                (None, "missing_field"),
                ((), "invalid_field"),
                (("",), "invalid_field"),
                (("ok", " "), "invalid_field"),
                (["ok"], "invalid_field"),
                ("ok", "invalid_field"),
            )
        ],
        *[
            (field, value, code)
            for field in NESTED_HEALTH_FLAGS
            for value, code in (
                (None, "missing_field"),
                (1, "invalid_field"),
                ("true", "invalid_field"),
            )
        ],
        *[
            (field, False, "unverified_reset" if field.startswith("reset.") else "unhealthy_check")
            for field in HEALTH_FLAGS
            if "." in field
        ],
        ("paths.evidence_root_fresh", False, "reused_evidence_root"),
        ("browser.instrumentation", None, "missing_field"),
        ("browser.instrumentation", ["console"], "invalid_field"),
        ("browser.instrumentation", "measured", "invalid_field"),
        ("browser.instrumentation", {}, "capability_unverified"),
        *[
            (
                "browser.instrumentation",
                {s: "measured" for s in readiness.REQUIRED_BROWSER_SIGNALS if s != missing},
                "capability_unverified",
            )
            for missing in readiness.REQUIRED_BROWSER_SIGNALS
        ],
        *[
            ("browser.instrumentation", _measured_signals(console=status), "capability_unverified")
            for status in ("unverified", "unavailable", "inapplicable", "MEASURED", None, True)
        ],
    ],
)
def test_nested_arm_field_refuses(field: str, value: object, code: str) -> None:
    pair = fixture_pair()
    pair[CURSOR] = _replace_nested(pair[CURSOR], field, value)

    report = check(pair, target="fixture")

    assert (report.capable, report.live_qualified, report.revision, report.fixture_digest) == (
        False,
        False,
        None,
        None,
    )
    assert report.refusals == (refusal(code, field, CURSOR),)


def test_extra_browser_signal_must_match_and_multiple_nested_refusals_collect() -> None:
    extra = _measured_signals(pageerror="measured")
    both = {p: _replace_nested(fixture_receipt(p), "browser.instrumentation", extra) for p in PROVIDERS}
    assert (check(both, target="fixture").capable, check(both, target="fixture").refusals) == (True, ())

    one = fixture_pair()
    one[CURSOR] = both[CURSOR]
    one_report = check(one, target="fixture")
    assert (one_report.capable, one_report.refusals) == (False, (refusal("field_mismatch", "browser", "pair"),))

    bad_pair = fixture_pair()
    arm = bad_pair[CURSOR]
    bad_pair[CURSOR] = replace(
        arm,
        control=None,
        browser=replace(arm.browser, instrumentation={}, healthy=False),
        reset=replace(arm.reset, commands=()),
        paths=replace(arm.paths, evidence_root_fresh=False),
    )
    bad_report = check(bad_pair, target="fixture")
    assert (bad_report.capable, bad_report.live_qualified, bad_report.revision, bad_report.fixture_digest) == (
        False,
        False,
        None,
        None,
    )
    assert bad_report.refusals == (
        refusal("missing_field", "control", CURSOR),
        refusal("capability_unverified", "browser.instrumentation", CURSOR),
        refusal("unhealthy_check", "browser.healthy", CURSOR),
        refusal("invalid_field", "reset.commands", CURSOR),
        refusal("reused_evidence_root", "paths.evidence_root_fresh", CURSOR),
    )


@pytest.mark.parametrize("token", _untrusted_tokens(), ids=range(7))
def test_nested_arm_reasons_scrub_untrusted_text(token: str) -> None:
    base = fixture_receipt(CURSOR)
    mutated_arms = [
        *(replace(base, **{field: token}) for field in NESTED_OBJECT_FIELDS),
        _replace_nested(base, "control.case_bundle_hash", token),
        _replace_nested(base, "browser.instrumentation", token),
        _replace_nested(base, "browser.instrumentation", {token: "measured"}),
        _replace_nested(base, "browser.instrumentation", {s: token for s in readiness.REQUIRED_BROWSER_SIGNALS}),
        _replace_nested(base, "browser.healthy", token),
        _replace_nested(base, "reset.commands", token),
        _replace_nested(base, "boot.commands", token),
        _replace_nested(base, "doctor.commands", token),
        _replace_nested(base, "evidence.artifacts", token),
        _replace_nested(base, "paths.evidence_root_fresh", token),
        *(_replace_nested(base, field, [token]) for field in NESTED_TEXT_FIELDS),
    ]
    clean = fixture_receipt(CLAUDE)
    for bad in mutated_arms:
        report = check({CLAUDE: clean, CURSOR: bad}, target="fixture")
        assert report.capable is False
        assert report.refusals
        for item in report.refusals:
            for value in (item.code, item.field, item.provider, item.reason):
                assert token not in value
                assert not _HOME.search(value)
            assert redact(item.reason) == item.reason


REQUIRED_OPTIONAL_LOSSES = (
    *(f"browser:{signal}" for signal in readiness.REQUIRED_BROWSER_SIGNALS),
    *readiness.REQUIRED_CAPABILITIES,
)


@pytest.mark.parametrize("name", REQUIRED_OPTIONAL_LOSSES)
@pytest.mark.parametrize("target", ["fixture", "live"])
def test_same_required_loss_on_both_arms_refuses_each_arm(name: str, target: str) -> None:
    lost = {name: "unavailable"}
    if target == "live":
        pair = [
            live_receipt(p, env_manifest=manifest(p, origin="dispatched", missing_optional=lost)) for p in PROVIDERS
        ]
    else:
        pair = {p: _with_manifest(p, missing_optional=lost) for p in PROVIDERS}

    report = check(pair, target=target)

    assert (report.capable, report.live_qualified) == (False, False)
    assert report.refusals == tuple(
        refusal("capability_unverified", "env_manifest.missing_optional", p) for p in PROVIDERS
    )


@pytest.mark.parametrize("name", ["browser:pageerror", "pageerror", "browser:Weberror"])
def test_same_genuinely_optional_loss_on_both_arms_passes(name: str) -> None:
    lost = {name: "unavailable"}
    pair = [live_receipt(p, env_manifest=manifest(p, origin="dispatched", missing_optional=lost)) for p in PROVIDERS]
    live = check(pair)
    assert (live.capable, live.live_qualified, live.refusals) == (True, True, ())


@pytest.mark.parametrize(
    "key, value",
    [
        ("capabilities", {**manifest(CLAUDE)["capabilities"], "extra probe": True}),
        ("capabilities", {**manifest(CLAUDE)["capabilities"], "extra probe": 1}),
        ("capabilities", {**manifest(CLAUDE)["capabilities"], 1: "measured"}),
        ("missing_optional", {"pageerror": True}),
        ("missing_optional", {"pageerror": None}),
        ("missing_optional", {2: "unavailable"}),
    ],
)
def test_env_manifest_status_entries_must_be_text(key: str, value: object) -> None:
    pair = fixture_pair()
    pair[CURSOR] = _with_manifest(CURSOR, **{key: value})

    report = check(pair, target="fixture")

    assert report.refusals == (refusal("invalid_field", f"env_manifest.{key}", CURSOR),)


@pytest.mark.parametrize("status", [True, 1, None])
def test_extra_browser_signal_status_must_be_text(status: object) -> None:
    signals = _measured_signals(pageerror=status)
    pair = {p: _replace_nested(fixture_receipt(p), "browser.instrumentation", signals) for p in PROVIDERS}

    report = check(pair, target="fixture")

    assert report.refusals == tuple(refusal("invalid_field", "browser.instrumentation", p) for p in PROVIDERS)


def test_extra_capability_true_versus_one_refuses() -> None:
    caps = manifest(CLAUDE)["capabilities"]
    pair = {
        CLAUDE: _with_manifest(CLAUDE, capabilities={**caps, "extra probe": True}),
        CURSOR: _with_manifest(CURSOR, capabilities={**caps, "extra probe": 1}),
    }

    report = check(pair, target="fixture")

    assert report.capable is False
    assert report.refusals == tuple(refusal("invalid_field", "env_manifest.capabilities", p) for p in PROVIDERS)


@pytest.mark.parametrize("key", ["capabilities", "missing_optional", "untestable"])
def test_read_only_mapping_with_same_contents_passes(key: str) -> None:
    optional = {"pageerror": "unavailable"}
    pair = {p: _with_manifest(p, missing_optional=optional) for p in PROVIDERS}
    value = pair[CURSOR].env_manifest[key]
    pair[CURSOR] = _with_manifest(CURSOR, **{"missing_optional": optional, key: MappingProxyType(dict(value))})

    report = check(pair, target="fixture")

    assert (report.capable, report.refusals) == (True, ())

    browser = fixture_pair()
    browser[CURSOR] = _replace_nested(browser[CURSOR], "browser.instrumentation", MappingProxyType(_measured_signals()))
    assert check(browser, target="fixture").refusals == ()


@pytest.mark.parametrize(
    "left, right",
    [
        ({"a": True}, {"a": 1}),
        ({"a": 1}, {"a": 1.0}),
        ({"a": {"b": True}}, {"a": {"b": 1}}),
        ({"a": "x"}, {"a": "x", "b": "y"}),
    ],
)
def test_shared_mappings_compare_contents_with_strict_types(left, right) -> None:
    mismatch = readiness._check_same("browser", {CLAUDE: left, CURSOR: right})
    assert_refusal(mismatch, "field_mismatch", "browser", "pair")
    assert readiness._check_same("browser", {CLAUDE: left, CURSOR: MappingProxyType(dict(left))}) is None


DEMO_REVISION = "a1b2c3d4" * 5
DEMO_FIXTURE_DIGEST = "12345678" * 8
DEMO_GRADING_HASH = "9abcdef0" * 8
DEMO_CONTROL = ControlSpec(control_id="clean-dashboard", case_bundle_hash="f0e1d2c3" * 8)


class _FakeContext:
    def __init__(self, *unsupported: str) -> None:
        self.listeners: dict[str, list] = defaultdict(list)
        self.unsupported = unsupported

    def on(self, event: str, callback) -> None:
        if event in self.unsupported:
            raise NotImplementedError(event)
        self.listeners[event].append(callback)

    def remove_listener(self, event: str, callback) -> None:
        self.listeners[event].remove(callback)

    def emit(self, event: str, payload: object) -> None:
        for callback in list(self.listeners[event]):
            callback(payload)


class _FakePage:
    def __init__(self, *, unsupported: tuple[str, ...] = (), goto_error: Exception | None = None) -> None:
        self.context = _FakeContext(*unsupported)
        self.viewport_size = {"width": 1440, "height": 900}
        self._goto_error = goto_error
        self.visited: list[str] = []

    def goto(self, url: str) -> None:
        if self._goto_error is not None:
            raise self._goto_error
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=5) as response:
            body = response.read().decode("utf-8")
            status = response.status
        self.visited.append(url)
        request = SimpleNamespace(method="GET", resource_type="document", is_navigation_request=lambda: True)
        self.context.emit("response", SimpleNamespace(request=request, status=status))
        if "console.log(" in body:
            self.context.emit("console", SimpleNamespace(type="log"))


def _demonstrate(
    provider: str,
    workspace: Path,
    *,
    page: _FakePage | None = None,
    queue_db: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ArmReadinessReceipt:
    return readiness.demonstrate_arm_readiness(
        provider,
        revision=DEMO_REVISION,
        fixture_digest=DEMO_FIXTURE_DIGEST,
        grading_rules_hash=DEMO_GRADING_HASH,
        control=DEMO_CONTROL,
        limits=TrialLimits(),
        workspace=workspace,
        page=_FakePage() if page is None else page,
        now=FIXTURE_NOW,
        env=env,
        queue_db=queue_db,
    )


def _demonstrate_pair(tmp_path: Path) -> tuple[dict[str, ArmReadinessReceipt], dict[str, _FakePage]]:
    pages = {provider: _FakePage() for provider in PROVIDERS}
    receipts = {
        provider: _demonstrate(provider, tmp_path / f"ws-{provider}", page=pages[provider])
        for provider in PROVIDERS
    }
    return receipts, pages


from tests.loopback import port_of, reserved_port


def test_demonstrated_pair_is_fixture_ready(tmp_path: Path) -> None:
    assert "demonstrate_arm_readiness" in readiness.__all__
    receipts, pages = _demonstrate_pair(tmp_path)

    report = check(receipts, target="fixture")

    assert report == PairReadinessReport(
        capable=True,
        target="fixture",
        live_qualified=False,
        pair_enabled=False,
        launch_allowed=False,
        revision=DEMO_REVISION,
        fixture_digest=DEMO_FIXTURE_DIGEST,
        providers=PROVIDERS,
        refusals=(),
    )
    for root in ("workspace_root", "datastore_root", "evidence_root"):
        assert len({getattr(arm.paths, root) for arm in receipts.values()}) == len(PROVIDERS)

    for provider, arm in receipts.items():
        assert pages[provider].visited
        assert not any(pages[provider].context.listeners.values())
        assert arm.provider == provider
        assert arm.origin == "fixture"
        assert arm.env_manifest["origin"] == "rehearsal"
        assert arm.service_ready is True
        assert arm.boot.healthy is True
        assert arm.doctor.healthy is True
        assert (
            arm.reset.seed_ok,
            arm.reset.query_ok,
            arm.reset.snapshot_ok,
            arm.reset.restore_ok,
            arm.reset.digest_matched,
            arm.reset.verified,
        ) == (True, True, True, True, True, True)
        assert (arm.browser.healthy, arm.browser.console_collected, arm.browser.network_collected) == (True, True, True)
        assert (arm.evidence.collected, arm.evidence.manifest_verified) == (True, True)
        assert arm.paths.evidence_root_fresh is True

        manifests = list(Path(arm.paths.evidence_root).rglob("manifest.json"))
        assert len(manifests) == 1
        stored_manifest = json.loads(manifests[0].read_bytes())
        assert stored_manifest["commit"] == DEMO_REVISION
        assert stored_manifest["mismatches"] == []

        stored_result = json.loads((manifests[0].parent / "result.json").read_bytes())
        assert stored_result["commit"] == DEMO_REVISION
        assert stored_result["provider"] == provider
        assert stored_result["fixture_digest"] == DEMO_FIXTURE_DIGEST
        assert (manifests[0].parent / "browser.json").is_file()
        assert (manifests[0].parent / "datastore.json").is_file()


def test_demonstrated_pair_refused_live(tmp_path: Path) -> None:
    receipts, _ = _demonstrate_pair(tmp_path)

    report = check(receipts, target="live")

    assert (report.capable, report.target, report.live_qualified) == (False, "live", False)
    assert (report.revision, report.fixture_digest) == (None, None)
    assert report.refusals == tuple(
        refusal(SIMULATED, field, provider)
        for provider in PROVIDERS
        for field in ("origin", "env_manifest.origin")
    )


@pytest.mark.parametrize(
    "failure_kind",
    [
        "goto_raises",
        "doctor_cannot_connect",
        "production_workspace_state_dir",
        "production_workspace_orch_db",
        "existing_evidence_root",
    ],
)
def test_demonstration_failure_leaves_pair_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_kind: str
) -> None:
    claude_receipt = _demonstrate(CLAUDE, tmp_path / f"ws-{CLAUDE}")
    cursor_ws = tmp_path / f"ws-{CURSOR}"
    cursor_page = _FakePage()
    cursor_env: dict[str, str] | None = None

    if failure_kind == "goto_raises":
        cursor_page = _FakePage(goto_error=RuntimeError("browser navigation failed"))
    held = reserved_port() if failure_kind == "doctor_cannot_connect" else contextlib.nullcontext()
    with held as closed_sock:
        if closed_sock is not None:
            real_probe = readiness._probe_healthz
            closed_url = f"http://127.0.0.1:{port_of(closed_sock)}/healthz"
            monkeypatch.setattr(
                readiness, "_probe_healthz", lambda _url, *, timeout: real_probe(closed_url, timeout=timeout)
            )
        elif failure_kind == "production_workspace_state_dir":
            cursor_env = {"ORCH_STATE_DIR": str(cursor_ws)}
        elif failure_kind == "production_workspace_orch_db":
            cursor_env = {"ORCH_DB": str(cursor_ws / "orch.db")}
        elif failure_kind == "existing_evidence_root":
            (cursor_ws / f"{CURSOR}-readiness" / "evidence").mkdir(parents=True)

        cursor_receipt = _demonstrate(CURSOR, cursor_ws, page=cursor_page, env=cursor_env)

    if failure_kind.startswith("production_workspace"):
        assert not cursor_ws.exists()

    if failure_kind == "goto_raises":
        assert cursor_receipt.browser.healthy is False
        assert cursor_receipt.browser.console_collected is False
        assert cursor_receipt.browser.network_collected is False
        assert cursor_receipt.env_manifest["capabilities"][readiness.BROWSER] == "unavailable"
    elif failure_kind == "doctor_cannot_connect":
        assert cursor_receipt.doctor.healthy is False
        assert cursor_receipt.service_ready is False
        assert cursor_receipt.env_manifest["capabilities"][readiness.APP_SERVICES] == "unavailable"
    elif failure_kind == "production_workspace_state_dir":
        assert cursor_receipt.reset.verified is False
        assert cursor_receipt.reset.seed_ok is False
        assert cursor_receipt.env_manifest["capabilities"][readiness.DATASTORE] == "unavailable"
    elif failure_kind == "production_workspace_orch_db":
        assert cursor_receipt.env_manifest["complete"] is False
        assert cursor_receipt.env_manifest["parity"] is False
        assert cursor_receipt.env_manifest["capabilities"][readiness.DATASTORE] == "unavailable"
    elif failure_kind == "existing_evidence_root":
        assert cursor_receipt.paths.evidence_root_fresh is False
        assert cursor_receipt.evidence.collected is False
        assert cursor_receipt.evidence.manifest_verified is False
        assert cursor_receipt.env_manifest["capabilities"][readiness.ARTIFACTS] == "unavailable"

    report = check({CLAUDE: claude_receipt, CURSOR: cursor_receipt}, target="fixture")

    assert (report.capable, report.live_qualified) == (False, False)
    assert report.refusals


@pytest.mark.parametrize(
    "field, value",
    [
        ("env", []),
        ("env", {1: "value"}),
        ("env", {"ORCH_DB": Path("/tmp/queue.db")}),
        ("env", {"bad\x00key": "value"}),
        ("env", {"HOME": "bad\x00value"}),
        ("queue_db", "/tmp/queue.db"),
        ("queue_db", Path("queue.db")),
        ("queue_db", Path("/")),
        ("queue_db", Path("/tmp/link/../queue.db")),
        ("queue_db", Path("/tmp/bad\x00name")),
    ],
)
def test_invalid_isolation_inputs(field, value) -> None:
    report = check(fixture_pair(), target="fixture", **{field: value})
    assert not report.capable
    assert report.refusals == (refusal("invalid_field", field, "pair"),)


def test_isolation_symlink_loop(tmp_path: Path) -> None:
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    for kwargs, field in (
        ({"env": {"ORCH_STATE_DIR": str(loop)}}, "env"),
        ({"env": {"ORCH_DB": str(loop)}}, "env"),
        ({"queue_db": loop / "queue.db"}, "queue_db"),
    ):
        report = check(fixture_pair(), target="fixture", **kwargs)
        assert report.refusals == (refusal("invalid_field", field, "pair"),)
    pair = fixture_pair()
    pair[CLAUDE] = _replace_nested(pair[CLAUDE], "paths.workspace_root", str(loop / "arm"))
    report = check(pair, target="fixture")
    assert report.refusals == (refusal("invalid_field", "paths.workspace_root", CLAUDE),)


@pytest.mark.parametrize("root", ["workspace_root", "datastore_root", "evidence_root"])
@pytest.mark.parametrize("raw", ["relative", "/tmp/link/../arm", "/tmp/arm\x00"])
def test_isolation_invalid_root(root: str, raw: str) -> None:
    pair = fixture_pair()
    field = f"paths.{root}"
    pair[CURSOR] = _replace_nested(pair[CURSOR], field, raw)
    report = check(pair, target="fixture")
    assert report.refusals == (refusal("invalid_field", field, CURSOR),)


@pytest.mark.parametrize("root", ["workspace_root", "datastore_root", "evidence_root"])
def test_production_destinations(tmp_path: Path, root: str) -> None:
    home = tmp_path / "private-home"
    state = tmp_path / "state"
    state.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(state)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(state / "missing")
    db = tmp_path / "db" / "orch.db"
    queue = tmp_path / "queue" / "queue.db"
    env = {"HOME": str(home), "ORCH_STATE_DIR": str(state), "ORCH_DB": str(db)}
    field = f"paths.{root}"
    for path in (
        Path("/"),
        Path("/srv/orch/run"),
        home,
        home / ".local/state/factory",
        state,
        db.parent / "run",
        queue.parent / "run",
        alias,
        dangling,
        alias / "child",
    ):
        pair = fixture_pair()
        pair[CLAUDE] = _replace_nested(pair[CLAUDE], field, str(path))
        report = check(pair, target="fixture", env=env, queue_db=queue)
        assert not report.capable
        assert report.refusals == (refusal("production_destination", field, CLAUDE),), path


@pytest.mark.parametrize("exists", [True, False])
def test_reused_evidence_root_leaf_symlink(tmp_path: Path, exists: bool) -> None:
    target = tmp_path / "target"
    if exists:
        target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    pair = fixture_pair()
    pair[CURSOR] = _replace_nested(pair[CURSOR], "paths.evidence_root", f"{link}/")
    report = check(pair, target="fixture")
    assert report.refusals == (refusal("reused_evidence_root", "paths.evidence_root", CURSOR),)


@pytest.mark.parametrize(
    "workspace, db, evidence, valid",
    [
        ("ws", "db", "db", False),
        ("ws", "db", "db/ev", False),
        ("ws", "ev/db", "ev", False),
        ("ws", "ws", "ev", False),
        ("db/ws", "db", "ev", False),
        ("ws", "db", "ws", False),
        ("ev/ws", "db", "ev", False),
        ("ws", "alias", "ev", False),
        ("ws", "ws/db", "ws/ev", True),
        ("arm", "arm-db", "arm-ev", True),
        ("ws", "db", "alias/child", True),
    ],
)
def test_isolation_layout(tmp_path: Path, workspace: str, db: str, evidence: str, valid: bool) -> None:
    (tmp_path / "alias").symlink_to(tmp_path / "ev")
    paths = WorkspacePaths(*(str(tmp_path / part) for part in (workspace, db, evidence)), True)
    pair = fixture_pair()
    pair[CURSOR] = replace(pair[CURSOR], paths=paths)
    report = check(pair, target="fixture")
    assert report.capable is valid
    assert report.refusals == (() if valid else (refusal("invalid_field", "paths", CURSOR),))


@pytest.mark.parametrize("token", _untrusted_tokens(), ids=range(7))
def test_isolation_refusals_scrub_untrusted_text(tmp_path: Path, token: str) -> None:
    root = tmp_path / f"private-{token}"
    pair = fixture_pair()
    pair[CURSOR] = _replace_nested(pair[CURSOR], "paths.datastore_root", str(root))
    for kwargs in ({"env": {"ORCH_STATE_DIR": str(root)}}, {"queue_db": root / "queue.db"}):
        report = check(pair, target="fixture", **kwargs)
        assert report.refusals == (refusal("production_destination", "paths.datastore_root", CURSOR),)
        assert token not in repr(report)
        assert str(tmp_path) not in repr(report)


@pytest.mark.parametrize("destination", ["workspace", "db", "evidence"])
def test_demonstration_production_alias_no_writes(tmp_path: Path, destination: str) -> None:
    production = tmp_path / "protected"
    production.mkdir()
    workspace = tmp_path / "workspace"
    lane = workspace / f"{CLAUDE}-readiness"
    link = workspace if destination == "workspace" else lane / destination
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(production)
    before = set(tmp_path.rglob("*"))
    receipt = _demonstrate(CLAUDE, workspace, queue_db=production / "queue.db")
    assert set(tmp_path.rglob("*")) == before
    assert not receipt.reset.verified and not receipt.evidence.collected
    assert not receipt.env_manifest["complete"]


@pytest.mark.parametrize(
    "invalid", ["env", "queue_db", "workspace", "relative", "provider", "loop", "file", "dangling_db"]
)
def test_demonstration_invalid_isolation_no_writes(
    tmp_path: Path, invalid: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "workspace"
    provider = CLAUDE
    kwargs = {}
    if invalid == "env":
        kwargs["env"] = {"ORCH_DB": "bad\x00name"}
    elif invalid == "queue_db":
        kwargs["queue_db"] = Path("relative")
    elif invalid == "workspace":
        workspace = tmp_path / "child/../workspace"
    elif invalid == "relative":
        workspace = Path("workspace")
    elif invalid == "provider":
        provider = "../other"
    elif invalid == "loop":
        workspace.symlink_to(workspace)
    else:
        db = workspace / f"{provider}-readiness" / "db"
        db.parent.mkdir(parents=True)
        if invalid == "file":
            db.touch()
        else:
            db.symlink_to(tmp_path / "missing")
    before = set(tmp_path.rglob("*"))
    receipt = _demonstrate(provider, workspace, **kwargs)
    assert set(tmp_path.rglob("*")) == before
    assert not receipt.reset.verified and not receipt.evidence.collected
    assert not receipt.env_manifest["complete"]


@pytest.mark.parametrize("layout", ["existing", "db_alias", "evidence_alias", "repeat"])
def test_demonstration_preserves_evidence_root(tmp_path: Path, layout: str) -> None:
    lane = tmp_path / f"{CLAUDE}-readiness"
    root = lane / "evidence"
    if layout == "repeat":
        assert _demonstrate(CLAUDE, tmp_path).evidence.manifest_verified
    else:
        lane.mkdir()
        if layout == "evidence_alias":
            root.symlink_to(tmp_path / "existing")
        root.resolve().mkdir()
        if layout == "db_alias":
            (lane / "db").symlink_to(root)
    (root / "sentinel").write_bytes(b"retain me")

    def contents():
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    before = contents()
    receipt = _demonstrate(CLAUDE, tmp_path)
    assert contents() == before
    assert receipt.paths.evidence_root_fresh is False
    assert receipt.evidence == EvidenceCheck(False, False, ())
    report = check([receipt, fixture_receipt(CURSOR)], target="fixture")
    assert refusal("reused_evidence_root", "paths.evidence_root_fresh", CLAUDE) in report.refusals


def test_evidence_root_claimed_by_another_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / f"{CLAUDE}-readiness" / "evidence"
    root.parent.mkdir()
    mkdir = Path.mkdir

    def competing_mkdir(path, *args, **kwargs):
        if path == root and not root.exists():
            mkdir(root)
            (root / "sentinel").write_bytes(b"other run")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", competing_mkdir)
    receipt = _demonstrate(CLAUDE, tmp_path)
    assert list(root.iterdir()) == [root / "sentinel"]
    assert not receipt.paths.evidence_root_fresh
    assert not receipt.evidence.collected


def _arm_paths(tmp_path: Path, workspace: str, db: str, evidence: str) -> WorkspacePaths:
    return WorkspacePaths(*(str(tmp_path / part) for part in (workspace, db, evidence)), True)


def _shared(field: str, code: str = "shared_workspace") -> tuple[ReadinessRefusal, ...]:
    return tuple(refusal(code, f"paths.{field}", provider) for provider in PROVIDERS)


@pytest.mark.parametrize(
    "claude, cursor, expected",
    [
        (("a/ws", "a/db", "a/ev"), ("a/ws", "b/db", "b/ev"), _shared("workspace_root")),
        (("a/ws", "s/db", "a/ev"), ("b/ws", "s/db", "b/ev"), _shared("datastore_root")),
        (("a/ws", "a/db", "s/ev"), ("b/ws", "b/db", "s/ev"), _shared("evidence_root", "reused_evidence_root")),
        (("a/ws", "s/db", "a/ev"), ("b/ws", "s/db/inner", "b/ev"), _shared("datastore_root")),
        (("a/ws", "s/db/inner", "a/ev"), ("b/ws", "s/db", "b/ev"), _shared("datastore_root")),
        (
            ("a/ws", "a/db", "a/ev"),
            ("b/ws", "b/db", "a/ws/ev"),
            (
                refusal("shared_workspace", "paths.workspace_root", CLAUDE),
                refusal("shared_workspace", "paths.evidence_root", CURSOR),
            ),
        ),
        (("a/ws", "a/db", "a/ev"), ("b/ws", "link-db", "b/ev"), _shared("datastore_root")),
        (("a/ws", "missing/db", "a/ev"), ("b/ws", "link-missing", "b/ev"), _shared("datastore_root")),
        (
            ("a/ws", "a/db", "a/ev"),
            ("link-ws/child", "b/db", "b/ev"),
            _shared("workspace_root"),
        ),
    ],
    ids=[
        "same-workspace",
        "same-datastore",
        "same-evidence",
        "datastore-nested-in-peer",
        "peer-datastore-nested",
        "evidence-in-peer-workspace",
        "symlink-to-peer-datastore",
        "dangling-symlink-to-peer-datastore",
        "symlinked-parent-into-peer-workspace",
    ],
)
def test_cross_arm_overlap_refuses(tmp_path: Path, claude, cursor, expected) -> None:
    for name in ("a/ws", "a/db", "a/ev"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "link-db").symlink_to(tmp_path / "a/db")
    (tmp_path / "link-missing").symlink_to(tmp_path / "missing/db")
    (tmp_path / "link-ws").symlink_to(tmp_path / "a/ws")
    pair = fixture_pair()
    pair[CLAUDE] = replace(pair[CLAUDE], paths=_arm_paths(tmp_path, *claude))
    pair[CURSOR] = replace(pair[CURSOR], paths=_arm_paths(tmp_path, *cursor))
    report = check(pair, target="fixture")
    assert report.capable is False
    assert report.refusals == expected


@pytest.mark.parametrize(
    "claude, cursor",
    [
        (("x/arm", "x/arm-db", "x/arm-ev"), ("x/arm2", "x/arm2-db", "x/arm2-ev")),
        (("ws", "db", "ev"), ("ws-db", "db2", "ev2")),
    ],
)
def test_cross_arm_sibling_prefix_paths_pass(tmp_path: Path, claude, cursor) -> None:
    pair = fixture_pair()
    pair[CLAUDE] = replace(pair[CLAUDE], paths=_arm_paths(tmp_path, *claude))
    pair[CURSOR] = replace(pair[CURSOR], paths=_arm_paths(tmp_path, *cursor))
    report = check(pair, target="fixture")
    assert report.capable is True
    assert report.refusals == ()


def test_cross_arm_overlap_skips_already_refused_root(tmp_path: Path) -> None:
    pair = fixture_pair()
    for provider in PROVIDERS:
        pair[provider] = _replace_nested(pair[provider], "paths.datastore_root", "relative")
    report = check(pair, target="fixture")
    assert report.refusals == _shared("datastore_root", "invalid_field")


@pytest.mark.parametrize("mutated", PROVIDERS)
def test_two_arm_cross_isolation(tmp_path: Path, mutated: str) -> None:
    receipts = {provider: _demonstrate(provider, tmp_path) for provider in PROVIDERS}
    report = check(receipts, target="fixture")
    assert report.capable is True
    assert report.refusals == ()

    handles = {
        provider: qa_fixture_db.claim(
            arm.paths.datastore_root,
            "fixture.sqlite",
            lane=f"{provider}-readiness",
            run_id=f"readiness-{DEMO_REVISION[:12]}",
        )
        for provider, arm in receipts.items()
    }
    (peer,) = (provider for provider in PROVIDERS if provider != mutated)

    def workspace_files(provider: str) -> dict[Path, bytes]:
        root = Path(receipts[provider].paths.workspace_root)
        return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    baseline = qa_fixture_db.aggregate(handles[mutated])
    peer_aggregate = qa_fixture_db.aggregate(handles[peer])
    peer_files = workspace_files(peer)

    with qa_fixture_db.open_readwrite(handles[mutated]) as conn:
        conn.execute("UPDATE readiness_items SET state = ? WHERE id = 1", ("mutated",))
        conn.execute("INSERT INTO readiness_items (id, control_id, state) VALUES (?, ?, ?)", (9, "x", "extra"))
        conn.execute("DELETE FROM readiness_items WHERE id = 2")
        conn.commit()
    (Path(receipts[mutated].paths.workspace_root) / "scratch.txt").write_bytes(b"arm-local change")

    assert qa_fixture_db.aggregate(handles[mutated]) != baseline
    assert qa_fixture_db.aggregate(handles[peer]) == peer_aggregate
    assert workspace_files(peer) == peer_files

    qa_fixture_db.restore(handles[mutated])
    assert qa_fixture_db.aggregate(handles[mutated]) == baseline
    assert qa_fixture_db.snapshot_aggregate(handles[mutated]) == baseline
    assert qa_fixture_db.aggregate(handles[peer]) == peer_aggregate
    assert workspace_files(peer) == peer_files


@pytest.mark.parametrize("subdir", ["", "subdir", "subdir/deeper"])
@pytest.mark.parametrize("relative", [False, True])
def test_cross_arm_workspace_nested_through_intermediate_symlink(tmp_path: Path, subdir: str, relative: bool) -> None:
    a = _demonstrate(CLAUDE, tmp_path)
    a_root = Path(a.paths.workspace_root)
    linked = a_root / subdir
    linked.mkdir(parents=True, exist_ok=True)
    (tmp_path / "external").mkdir()
    (tmp_path / "alias").symlink_to(os.path.relpath(linked, tmp_path) if relative else linked)
    (linked / "out").symlink_to(tmp_path / "external")
    b = _demonstrate(CURSOR, tmp_path / "alias/out")
    assert Path(b.paths.workspace_root).samefile(linked / "out" / Path(b.paths.workspace_root).name)

    report = check({CLAUDE: a, CURSOR: b}, target="fixture")

    assert report.capable is False
    assert refusal("shared_workspace", "paths.workspace_root", CLAUDE) in report.refusals
    assert refusal("shared_workspace", "paths.workspace_root", CURSOR) in report.refusals


def test_cross_arm_workspace_beside_peer_through_symlink_passes(tmp_path: Path) -> None:
    a = _demonstrate(CLAUDE, tmp_path / "a")
    (tmp_path / "external").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "external")
    b = _demonstrate(CURSOR, tmp_path / "alias")

    report = check({CLAUDE: a, CURSOR: b}, target="fixture")

    assert report.capable is True
    assert report.refusals == ()


def _case_insensitive_stat(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    real_stat = readiness.os.stat
    folded = str(root).casefold()

    def stat(path, *args, **kwargs):
        text = os.fspath(path)
        if text.casefold() == folded or text.casefold().startswith(folded + os.sep):
            text = str(root) + text[len(folded) :]
        return real_stat(text, *args, **kwargs)

    monkeypatch.setattr(readiness.os, "stat", stat)


@pytest.mark.parametrize(
    "field, code",
    [("workspace_root", "shared_workspace"), ("evidence_root", "reused_evidence_root")],
)
@pytest.mark.parametrize("suffix", ["", "/inner"])
def test_cross_arm_case_alias_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, code: str, suffix: str
) -> None:
    root = tmp_path / "CaseRoot"
    root.mkdir()
    _case_insensitive_stat(monkeypatch, root)
    pair = fixture_pair()
    pair[CLAUDE] = _replace_nested(pair[CLAUDE], f"paths.{field}", str(root))
    pair[CURSOR] = _replace_nested(pair[CURSOR], f"paths.{field}", str(tmp_path / "caseroot") + suffix)

    report = check(pair, target="fixture")

    assert report.capable is False
    assert report.refusals == _shared(field, code)


def test_cross_arm_distinct_existing_roots_pass_identity_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "CaseRoot"
    root.mkdir()
    (tmp_path / "other").mkdir()
    _case_insensitive_stat(monkeypatch, root)
    pair = fixture_pair()
    pair[CLAUDE] = _replace_nested(pair[CLAUDE], "paths.workspace_root", str(root))
    pair[CURSOR] = _replace_nested(pair[CURSOR], "paths.workspace_root", str(tmp_path / "other"))

    report = check(pair, target="fixture")

    assert report.capable is True


def _canonical_json(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _assert_blinding_violation(
    fn,
    *args: object,
    expected_provider: str = "pair",
    secrets: tuple[str, ...] = (),
    **kwargs: object,
) -> None:
    expected = safe_reason("blinding_violation", "payload", expected_provider)
    with pytest.raises(ValueError) as caught:
        fn(*args, **kwargs)
    message = str(caught.value)
    assert message == expected
    assert caught.value.args == (expected,)
    assert redact(message) == message
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None or caught.value.__suppress_context__
    assert not _HOME.search(message)
    for secret in secrets:
        assert secret not in message


def test_blinded_payload_exports_and_parity(tmp_path: Path) -> None:
    assert {"blinded_arm_payload", "assert_blinded_payload"} <= set(readiness.__all__)
    assert safe_reason("blinding_violation", "payload", CLAUDE) == f"{CLAUDE}: payload breaks grader blinding"
    assert safe_reason("blinding_violation", "payload", "pair") == "pair: payload breaks grader blinding"
    assert (
        safe_reason("blinding_violation", "payload", "other-cloud")
        == "unknown_provider: payload breaks grader blinding"
    )

    pair = {
        CLAUDE: fixture_receipt(
            CLAUDE,
            origin="fixture",
            recorded_at=FIXTURE_NOW - 120,
            service_ready=True,
            evidence=EvidenceCheck(collected=True, manifest_verified=True, artifacts=("claude.json",)),
            env_manifest=manifest(CLAUDE, origin="fixture"),
            paths=WorkspacePaths("/var/tmp/arm-a/ws", "/var/tmp/arm-a/db", "/var/tmp/arm-a/ev", True),
        ),
        CURSOR: fixture_receipt(
            CURSOR,
            origin="live",
            recorded_at=FIXTURE_NOW - 5,
            service_ready=False,
            evidence=EvidenceCheck(collected=False, manifest_verified=False, artifacts=("cursor.json",)),
            env_manifest=manifest(CURSOR, origin="dispatched", missing_optional={"pageerror": "unavailable"}),
            paths=WorkspacePaths("/Users/operator/arm-b/ws", "/Users/operator/arm-b/db", "/Users/operator/arm-b/ev", False),
        ),
    }
    payloads = {provider: readiness.blinded_arm_payload(arm) for provider, arm in pair.items()}
    encoded = {provider: _canonical_json(payload) for provider, payload in payloads.items()}

    assert payloads[CLAUDE] == payloads[CURSOR]
    assert encoded[CLAUDE] == encoded[CURSOR]
    assert redact(encoded[CLAUDE]) == encoded[CLAUDE]

    sample = payloads[CLAUDE]
    assert set(sample) == {
        "revision",
        "fixture_digest",
        "grading_rules_hash",
        "control",
        "browser",
        "limits",
        "boot",
        "doctor",
        "reset",
    }
    assert sample["revision"] == bytes.fromhex("b" * 40).hex(":", 4)
    assert sample["fixture_digest"] == bytes.fromhex("c" * 64).hex(":", 8)
    assert sample["grading_rules_hash"] == bytes.fromhex("d" * 64).hex(":", 8)
    assert sample["control"] == {
        "control_id": "clean-dashboard",
        "case_bundle_hash": bytes.fromhex("a" * 64).hex(":", 8),
    }
    assert sample["browser"] == {
        "profile": "chromium-1440x900",
        "signals": list(readiness.REQUIRED_BROWSER_SIGNALS),
    }
    assert sample["limits"] == {
        "timeout_seconds": readiness.MAX_TIMEOUT_SECONDS,
        "result_bytes": MAX_RESULT_BYTES,
        "bundle_bytes": MAX_BUNDLE_BYTES,
    }
    assert sample["boot"] == ["boot"]
    assert sample["doctor"] == ["doctor"]
    assert sample["reset"] == ["seed", "reset"]
    for leaked in (CLAUDE, CURSOR, "arm-a", "arm-b", "operator", "recorded_at", "env_manifest", "evidence", "paths"):
        assert leaked not in encoded[CLAUDE]

    demo_receipts, _ = _demonstrate_pair(tmp_path)
    demo_payloads = {provider: readiness.blinded_arm_payload(arm) for provider, arm in demo_receipts.items()}
    demo_encoded = {provider: _canonical_json(payload) for provider, payload in demo_payloads.items()}
    assert demo_payloads[CLAUDE] == demo_payloads[CURSOR]
    assert demo_encoded[CLAUDE] == demo_encoded[CURSOR]
    assert redact(demo_encoded[CLAUDE]) == demo_encoded[CLAUDE]
    assert demo_payloads[CLAUDE]["revision"] == bytes.fromhex(DEMO_REVISION).hex(":", 4)
    assert demo_payloads[CLAUDE]["fixture_digest"] == bytes.fromhex(DEMO_FIXTURE_DIGEST).hex(":", 8)
    assert demo_payloads[CLAUDE]["grading_rules_hash"] == bytes.fromhex(DEMO_GRADING_HASH).hex(":", 8)
    assert demo_payloads[CLAUDE]["control"]["case_bundle_hash"] == bytes.fromhex(DEMO_CONTROL.case_bundle_hash).hex(
        ":", 8
    )
    assert demo_payloads[CLAUDE]["doctor"] == ["http-get:/healthz"]

    wrapped = MappingProxyType(
        {
            **sample,
            "control": MappingProxyType(dict(sample["control"])),
            "browser": MappingProxyType({"profile": sample["browser"]["profile"], "signals": readiness.REQUIRED_BROWSER_SIGNALS}),
            "limits": MappingProxyType(dict(sample["limits"])),
            "boot": tuple(sample["boot"]),
            "doctor": tuple(sample["doctor"]),
            "reset": tuple(sample["reset"]),
        }
    )
    normalized = readiness.assert_blinded_payload(wrapped)
    assert normalized == sample
    assert normalized is not sample
    normalized["boot"].append("mutated")
    normalized["control"]["control_id"] = "mutated"
    assert sample["boot"] == ["boot"]
    assert sample["control"]["control_id"] == "clean-dashboard"


def test_simulated_arms_receive_only_blinded_payload(tmp_path: Path) -> None:
    receipts, _ = _demonstrate_pair(tmp_path)
    inboxes: dict[str, list[str]] = {provider: [] for provider in PROVIDERS}
    forbidden = [
        "expected-answer-key-42",
        "peer-run-id-77",
        *(
            getattr(arm.paths, root)
            for arm in receipts.values()
            for root in ("workspace_root", "datastore_root", "evidence_root")
        ),
    ]

    def dispatch(provider: str, candidate: object) -> None:
        validated = readiness.assert_blinded_payload(candidate, forbidden_values=forbidden, provider=provider)
        inboxes[provider].append(_canonical_json(validated))

    for provider, arm in receipts.items():
        dispatch(provider, readiness.blinded_arm_payload(arm, forbidden_values=forbidden))

    assert len(inboxes[CLAUDE]) == 1
    assert len(inboxes[CURSOR]) == 1
    assert inboxes[CLAUDE][0] == inboxes[CURSOR][0]
    delivered = inboxes[CLAUDE][0]
    assert redact(delivered) == delivered
    for private in (*PROVIDERS, "local-docker", "anthropic", str(tmp_path), *forbidden, "env_manifest", "recorded_at"):
        assert private not in delivered

    base = readiness.blinded_arm_payload(receipts[CLAUDE])
    blocked_candidates: list[tuple[object, tuple[str, ...]]] = [
        (receipts[CURSOR], (str(tmp_path), receipts[CURSOR].paths.workspace_root)),
        ({**base, "answer_key": "expected-answer-key-42"}, ("expected-answer-key-42",)),
        ({**base, "peer_run_id": "peer-run-id-77"}, ("peer-run-id-77",)),
        ({**base, "provider": CURSOR}, ()),
        ({**base, "control": {**base["control"], "control_id": "expected-answer-key-42"}}, ("expected-answer-key-42",)),
        ({**base, "boot": [receipts[CURSOR].paths.workspace_root]}, (receipts[CURSOR].paths.workspace_root,)),
        ({**base, "boot": ["seed --root /workspace/alex/qa-db"]}, ("/workspace/alex/qa-db",)),
        ({**base, "boot": ["boot --password=demo-only"]}, ("demo-only", "--password")),
        ({**base, "boot": ["boot --password demo-only"]}, ("demo-only", "--password")),
        ({**base, "boot": ["boot", "--password", "demo-only"]}, ("demo-only", "--password")),
        ({**base, "boot": ["boot", "--user", "alice:demo-only"]}, ("alice:demo-only", "demo-only")),
        ({**base, "boot": ["curl", "-u", "alice:demo-only"]}, ("alice:demo-only", "demo-only")),
        ({**base, "doctor": ["curl", "--user", "Alice Smith:demo-only"]}, ("Alice Smith:demo-only", "demo-only")),
        ({**base, "doctor": ["curl", "-u", "Alice Smith:demo-only"]}, ("Alice Smith:demo-only", "demo-only")),
    ]
    for bad, secrets in blocked_candidates:
        _assert_blinding_violation(dispatch, CURSOR, bad, expected_provider=CURSOR, secrets=secrets)
    for field, bad_commands, secrets in (
        ("boot", ("seed --root /workspace/alex/qa-db",), ("/workspace/alex/qa-db",)),
        ("boot", ("boot --password=demo-only",), ("demo-only", "--password")),
        ("boot", ("boot --password demo-only",), ("demo-only", "--password")),
        ("boot", ("boot", "--password", "demo-only"), ("demo-only", "--password")),
        ("boot", ("boot", "--user", "alice:demo-only"), ("alice:demo-only", "demo-only")),
        ("boot", ("curl", "-u", "alice:demo-only"), ("alice:demo-only", "demo-only")),
        ("doctor", ("curl", "--user", "Alice Smith:demo-only"), ("Alice Smith:demo-only", "demo-only")),
        ("doctor", ("curl", "-u", "Alice Smith:demo-only"), ("Alice Smith:demo-only", "demo-only")),
    ):
        tainted_pair = fixture_pair(**{field: CommandCheck(commands=bad_commands, healthy=True)})
        for provider, arm in tainted_pair.items():
            _assert_blinding_violation(
                lambda a=arm, p=provider: dispatch(p, readiness.blinded_arm_payload(a, forbidden_values=forbidden)),
                expected_provider=provider,
                secrets=secrets,
            )
    assert len(inboxes[CLAUDE]) == 1
    assert len(inboxes[CURSOR]) == 1

    safe_pair = fixture_pair(
        boot=CommandCheck(commands=("seed --fixture fixtures/clean.sql --port 8080", "./scripts/boot.sh --bypass-cache --user alice"), healthy=True),
        doctor=CommandCheck(commands=("http-get:/healthz",), healthy=True),
    )
    for provider, arm in safe_pair.items():
        dispatch(provider, readiness.blinded_arm_payload(arm, forbidden_values=forbidden))
    assert len(inboxes[CLAUDE]) == 2
    assert len(inboxes[CURSOR]) == 2
    assert inboxes[CLAUDE][1] == inboxes[CURSOR][1]

    for expected_deliveries, split_safe_pair in enumerate(
        (
            fixture_pair(
                boot=CommandCheck(commands=("boot", "--user", "alice"), healthy=True),
                doctor=CommandCheck(commands=("curl", "-u", "alice", "http-get:/healthz"), healthy=True),
            ),
            fixture_pair(
                boot=CommandCheck(commands=("boot", "--user", "Alice Smith"), healthy=True),
                doctor=CommandCheck(commands=("curl", "-u", "Alice Smith", "http-get:/healthz"), healthy=True),
            ),
        ),
        start=3,
    ):
        for provider, arm in split_safe_pair.items():
            dispatch(provider, readiness.blinded_arm_payload(arm, forbidden_values=forbidden))
        assert len(inboxes[CLAUDE]) == expected_deliveries
        assert len(inboxes[CURSOR]) == expected_deliveries
        assert inboxes[CLAUDE][-1] == inboxes[CURSOR][-1]


@pytest.mark.parametrize(
    "bad_payload",
    [fixture_receipt(), None, [], "payload", 42, ("revision", "x")],
    ids=["raw-receipt", "none", "list", "str", "int", "tuple"],
)
def test_blinded_payload_rejects_non_mappings_and_raw_receipts(bad_payload: object) -> None:
    _assert_blinding_violation(
        readiness.assert_blinded_payload, bad_payload, expected_provider=CLAUDE, provider=CLAUDE
    )
    if not isinstance(bad_payload, ArmReadinessReceipt):
        _assert_blinding_violation(readiness.blinded_arm_payload, bad_payload, expected_provider="pair")


@pytest.mark.parametrize(
    "extra_key",
    [
        "provider",
        "origin",
        "paths",
        "env_manifest",
        "evidence",
        "recorded_at",
        "service_ready",
        "expected_result",
        "answer_key",
        "judged_by",
        "doctor_status",
        "peer_result",
        "peer_run_id",
        "run_id",
        "lane",
        "order_index",
    ],
)
def test_blinded_payload_rejects_extra_top_level_keys(extra_key: str) -> None:
    payload = readiness.blinded_arm_payload(fixture_receipt())
    payload[extra_key] = "secret-evaluator-value"
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        payload,
        expected_provider=CURSOR,
        provider=CURSOR,
        secrets=("secret-evaluator-value", extra_key),
    )


def test_blinded_payload_rejects_missing_nested_duplicate_and_non_str_keys() -> None:
    base = readiness.blinded_arm_payload(fixture_receipt())
    for key in list(base):
        trimmed = {k: v for k, v in base.items() if k != key}
        _assert_blinding_violation(
            readiness.assert_blinded_payload, trimmed, expected_provider=CLAUDE, provider=CLAUDE
        )

    for section in ("control", "browser", "limits"):
        for key in list(base[section]):
            mutated = {**base, section: {k: v for k, v in base[section].items() if k != key}}
            _assert_blinding_violation(
                readiness.assert_blinded_payload, mutated, expected_provider=CLAUDE, provider=CLAUDE
            )
        with_extra = {**base, section: {**base[section], "answer_key": "secret-nested"}}
        _assert_blinding_violation(
            readiness.assert_blinded_payload,
            with_extra,
            expected_provider=CLAUDE,
            provider=CLAUDE,
            secrets=("secret-nested",),
        )
        _assert_blinding_violation(
            readiness.assert_blinded_payload,
            {**base, section: "bad"},
            expected_provider=CLAUDE,
            provider=CLAUDE,
        )

    repeated = _RepeatedItems([*base.items(), ("revision", base["revision"])])
    _assert_blinding_violation(
        readiness.assert_blinded_payload, repeated, expected_provider=CLAUDE, provider=CLAUDE
    )

    class _SubStr(str):
        pass

    sub_keyed = {_SubStr("revision") if k == "revision" else k: v for k, v in base.items()}
    _assert_blinding_violation(
        readiness.assert_blinded_payload, sub_keyed, expected_provider=CLAUDE, provider=CLAUDE
    )


@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: {**p, "revision": "b" * 40},
        lambda p: {**p, "revision": DEMO_REVISION},
        lambda p: {**p, "revision": bytes.fromhex("b" * 40).hex(":", 8)},
        lambda p: {**p, "revision": bytes.fromhex("b" * 40).hex(":", 4).upper()},
        lambda p: {**p, "revision": p["revision"] + "\n"},
        lambda p: {**p, "fixture_digest": "c" * 64},
        lambda p: {**p, "fixture_digest": DEMO_FIXTURE_DIGEST},
        lambda p: {**p, "fixture_digest": bytes.fromhex("c" * 64).hex(":", 4)},
        lambda p: {**p, "fixture_digest": "sha256:" + "c" * 64},
        lambda p: {**p, "grading_rules_hash": "d" * 64},
        lambda p: {**p, "control": {**p["control"], "case_bundle_hash": "a" * 64}},
        lambda p: {**p, "control": {**p["control"], "control_id": "run-" + "a" * 32}},
        lambda p: {**p, "browser": {**p["browser"], "profile": "prof-" + DEMO_REVISION}},
        lambda p: {**p, "boot": ["boot", DEMO_FIXTURE_DIGEST]},
        lambda p: {**p, "doctor": ["doctor-" + "F" * 40]},
        lambda p: {**p, "reset": ["reset-" + "0" * 32]},
    ],
    ids=[
        "rev-ungrouped-pure",
        "rev-ungrouped-mixed",
        "rev-wrong-chunks",
        "rev-upper",
        "rev-newline",
        "fixture-ungrouped-pure",
        "fixture-ungrouped-mixed",
        "fixture-wrong-chunks",
        "fixture-sha256-prefix",
        "grading-ungrouped",
        "bundle-ungrouped",
        "smuggled-32hex-control",
        "smuggled-sha1-browser",
        "smuggled-sha256-boot",
        "smuggled-upper-doctor",
        "smuggled-digits-reset",
    ],
)
def test_blinded_payload_rejects_ungrouped_and_malformed_digests(mutator) -> None:
    payload = mutator(readiness.blinded_arm_payload(fixture_receipt()))
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        payload,
        expected_provider=CLAUDE,
        provider=CLAUDE,
        secrets=(DEMO_REVISION, DEMO_FIXTURE_DIGEST, "a" * 32),
    )


@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: {**p, "limits": {**p["limits"], "timeout_seconds": 0}},
        lambda p: {**p, "limits": {**p["limits"], "timeout_seconds": -1}},
        lambda p: {**p, "limits": {**p["limits"], "timeout_seconds": readiness.MAX_TIMEOUT_SECONDS + 1}},
        lambda p: {**p, "limits": {**p["limits"], "timeout_seconds": True}},
        lambda p: {**p, "limits": {**p["limits"], "timeout_seconds": 1800.0}},
        lambda p: {**p, "limits": {**p["limits"], "result_bytes": MAX_RESULT_BYTES + 1}},
        lambda p: {**p, "limits": {**p["limits"], "bundle_bytes": MAX_BUNDLE_BYTES + 1}},
        lambda p: {**p, "browser": {**p["browser"], "signals": list(readiness.REQUIRED_BROWSER_SIGNALS[:-1])}},
        lambda p: {**p, "browser": {**p["browser"], "signals": [*readiness.REQUIRED_BROWSER_SIGNALS, "pageerror"]}},
        lambda p: {**p, "browser": {**p["browser"], "signals": list(reversed(readiness.REQUIRED_BROWSER_SIGNALS))}},
        lambda p: {**p, "browser": {**p["browser"], "signals": set(readiness.REQUIRED_BROWSER_SIGNALS)}},
        lambda p: {**p, "browser": {**p["browser"], "signals": "console"}},
        lambda p: {**p, "browser": {**p["browser"], "profile": "   "}},
        lambda p: {**p, "control": {**p["control"], "control_id": ""}},
        lambda p: {**p, "boot": []},
        lambda p: {**p, "boot": "boot"},
        lambda p: {**p, "boot": b"boot"},
        lambda p: {**p, "doctor": [""]},
        lambda p: {**p, "doctor": ["  "]},
        lambda p: {**p, "reset": [123]},
    ],
)
def test_blinded_payload_rejects_invalid_limits_signals_and_commands(mutator) -> None:
    payload = mutator(readiness.blinded_arm_payload(fixture_receipt()))
    _assert_blinding_violation(
        readiness.assert_blinded_payload, payload, expected_provider=CURSOR, provider=CURSOR
    )


def test_blinded_arm_payload_rejects_invalid_receipt_sections() -> None:
    arm = fixture_receipt(CLAUDE)
    bad_arms = [
        replace(arm, revision="bad"),
        replace(arm, fixture_digest="c" * 63),
        replace(arm, grading_rules_hash="D" * 64),
        replace(arm, control=None),
        replace(arm, browser={}),
        replace(arm, limits=None),
        replace(arm, boot=replace(arm.boot, commands="boot")),
        replace(arm, doctor=replace(arm.doctor, commands=["doctor"])),
        replace(arm, reset=None),
    ]
    for bad in bad_arms:
        _assert_blinding_violation(readiness.blinded_arm_payload, bad, expected_provider=CLAUDE)


@pytest.mark.parametrize(
    "host_path",
    [
        "/Users/alice/factory",
        "/home/bob/.ssh",
        "/root/secret",
        "/tmp/run-1",
        "/tmp",
        "/var/tmp/arm-a",
        "/private/var/folders/xx",
        "/etc/passwd",
        "/srv/orch/queue",
        "/opt/homebrew/bin/tool",
        "/mnt/c/work",
        "/Volumes/MacintoshHD/repo",
        "/workspace/alex/qa-db",
        "/app/data/qa.sqlite",
        "/",
        "seed --root /workspace/alex/qa-db",
        "seed --root=/workspace/alex/qa-db",
        'seed --root "/workspace/alex/qa-db"',
        "seed --root '/workspace/alex/qa-db'",
        "seed -C/workspace/alex/qa-db",
        "seed </workspace/alex/qa-db",
        "seed --root /",
        "file:/workspace/alex/qa-db",
        "docker run -v ./data:/workspace/data",
        "http-get:/healthz --root /workspace/alex/qa-db",
        "http-get:/Users/alice/secret",
        "http-get:/healthz/../secret",
        "seed --root ~alex/qa-db",
        "seed --root ../alex/qa-db",
        r"seed --root \workspace\alex\qa-db",
        "~/secrets",
        r"~\secrets",
        r"C:\Users\alice\work",
        "D:/work/proj",
        r"\\fileserver\share\run",
    ],
)
def test_blinded_payload_rejects_host_and_private_paths(host_path: str) -> None:
    base = readiness.blinded_arm_payload(fixture_receipt())
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        {**base, "control": {**base["control"], "control_id": f"ctrl {host_path}"}},
        expected_provider=CLAUDE,
        provider=CLAUDE,
        secrets=(host_path,),
    )
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        {**base, "boot": [host_path]},
        expected_provider=CURSOR,
        provider=CURSOR,
        secrets=(host_path,),
    )


@pytest.mark.parametrize(
    "safe_commands",
    [
        ("http-get:/healthz",),
        ("http-get:/api/healthz",),
        ("http-head:/ready",),
        ("seed --fixture fixtures/clean.sql",),
        ("./scripts/boot.sh --port 8080 --retries 3",),
        ("boot --bypass-cache --author alice --user bob",),
        ("boot", "--user", "alice"),
        ("curl", "-u", "alice"),
        ("boot", "--user", "alice", "http-get:/healthz"),
        ("curl", "--user", "Alice Smith"),
        ("curl", "-u", "Alice Smith"),
        ("curl", "--user", "Alice Smith", "http-get:/healthz"),
        ("curl", "-u", "Alice Smith", "http-get:/healthz"),
        ("curl", "-u", "O'Brien", "http-get:/healthz"),
        ("curl", "--user=Alice Smith"),
        ('curl --user "Alice Smith" http-get:/healthz',),
        ("curl -u 'Alice Smith' http-get:/healthz",),
        ("curl --user Alice\\ Smith http-get:/healthz",),
        ("curl", "--user-agent", "qa-probe:v1"),
    ],
)
def test_blinded_payload_allows_supported_routes_and_relative_commands(safe_commands: tuple[str, ...]) -> None:
    arm = fixture_receipt(CLAUDE, doctor=CommandCheck(commands=safe_commands, healthy=True))
    built = readiness.blinded_arm_payload(arm)
    assert readiness.assert_blinded_payload(built, provider=CLAUDE)["doctor"] == list(safe_commands)


@pytest.mark.parametrize(
    "hint",
    [
        "claude-cloud",
        "cursor-cloud",
        "local-docker",
        "claude",
        "CLAUDE",
        "Cursor",
        "anthropic",
        "arm_claude_1",
        "worker_cursor_2",
    ],
)
def test_blinded_payload_rejects_provider_names_and_hints(hint: str) -> None:
    base = readiness.blinded_arm_payload(fixture_receipt())
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        {**base, "control": {**base["control"], "control_id": f"case-{hint}"}},
        expected_provider="pair",
        provider="pair",
        secrets=(hint,),
    )
    tainted_arm = fixture_receipt(CLAUDE, boot=CommandCheck(commands=(f"run-{hint}",), healthy=True))
    _assert_blinding_violation(
        readiness.blinded_arm_payload,
        tainted_arm,
        expected_provider=CLAUDE,
        secrets=() if hint in CLAUDE else (hint,),
    )


@pytest.mark.parametrize(
    "token",
    [
        *_untrusted_tokens(),
        "Authorization: Bearer topsecretvalue",
        "api_key=supersecret123",
        "https%3A%2F%2Fexample.com%2Fsecret",
        "-----BEGIN PRIVATE KEY-----",
        "cmd\x00injected",
        "cmd\tinjected",
        "cmd\rinjected",
    ],
    ids=range(14),
)
def test_blinded_payload_rejects_secrets_urls_emails_and_controls(token: str) -> None:
    base = readiness.blinded_arm_payload(fixture_receipt())
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        {**base, "control": {**base["control"], "control_id": token}},
        expected_provider=CLAUDE,
        provider=CLAUDE,
        secrets=(token,),
    )
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        {**base, "boot": [token]},
        expected_provider=token,
        provider=token,
        secrets=(token,),
    )


@pytest.mark.parametrize(
    "commands, secret",
    [
        (("boot --password demo-only",), "demo-only"),
        (("boot --password=demo-only",), "demo-only"),
        (('boot --password "demo-only"',), "demo-only"),
        (("boot --password 'demo-only'",), "demo-only"),
        (("boot", "--password", "demo-only"), "demo-only"),
        (("boot --passwd demo-only",), "demo-only"),
        (("boot --pass demo-only",), "demo-only"),
        (("boot --db-pass demo-only",), "demo-only"),
        (("boot --passphrase demo-only",), "demo-only"),
        (("boot --pwd demo-only",), "demo-only"),
        (("boot --token demo-only",), "demo-only"),
        (("boot --auth-token demo-only",), "demo-only"),
        (("boot --secret demo-only",), "demo-only"),
        (("boot --api-key demo-only",), "demo-only"),
        (("boot --apikey demo-only",), "demo-only"),
        (("boot --private-key demo-only",), "demo-only"),
        (("boot --auth demo-only",), "demo-only"),
        (("boot --cookie demo-only",), "demo-only"),
        (("boot --credential demo-only",), "demo-only"),
        (("boot --session demo-only",), "demo-only"),
        (("boot --signature demo-only",), "demo-only"),
        (("boot --jwt demo-only",), "demo-only"),
        (("boot -password demo-only",), "demo-only"),
        (("boot -token demo-only",), "demo-only"),
        (("DB_PASS=demo-only boot",), "demo-only"),
        (("curl -u alice:demo-only",), "demo-only"),
        (("boot --user alice:demo-only",), "demo-only"),
        (('boot --user "alice:demo-only"',), "demo-only"),
        (("boot", "--user", "alice:demo-only"), "demo-only"),
        (("curl", "-u", "alice:demo-only"), "demo-only"),
        (("curl", "--user", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "-u", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "-U", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "--proxy-user", "Alice Smith:demo-only"), "demo-only"),
        (("boot", "--username", "Alice Smith:demo-only"), "demo-only"),
        (("boot", "-user", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "-su", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "--user=Alice Smith:demo-only"), "demo-only"),
        (("curl", "-u=Alice Smith:demo-only"), "demo-only"),
        (("curl", "-uAlice Smith:demo-only"), "demo-only"),
        (("curl", "--user=", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "--user", "=", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "--user", "=Alice Smith:demo-only"), "demo-only"),
        (("curl --user", "Alice Smith:demo-only"), "demo-only"),
        (("curl", "--user", "alice: "), "alice: "),
        (('curl --user "Alice Smith:demo-only"',), "demo-only"),
        (("curl -u 'Alice Smith:demo-only'",), "demo-only"),
        (('curl --user="Alice Smith:demo-only"',), "demo-only"),
        (('curl -u"Alice Smith:demo-only"',), "demo-only"),
        (("curl --user Alice\\ Smith:demo-only",), "demo-only"),
        (('curl --user "Alice Smith":demo-only',), "demo-only"),
        (('curl --user alice:"demo only"',), "demo only"),
        (("curl", "-U", "alice:demo-only"), "demo-only"),
        (("curl", "--proxy-user", "alice:demo-only"), "demo-only"),
        (("boot", "--username", "alice:demo-only"), "demo-only"),
        (("boot", "-user", "alice:demo-only"), "demo-only"),
        (("curl", "-ualice:demo-only"), "demo-only"),
        (("curl", "-u", ":demo-only"), "demo-only"),
        (("boot", "--user=", "alice:demo-only"), "demo-only"),
        (("boot", "--user", "=", "alice:demo-only"), "demo-only"),
        (("curl", "-H", "Authorization:", "Bearer", "demo-only"), "demo-only"),
        (("curl", "-H", "Bearer", "demo-only"), "demo-only"),
        (("env", "DB_PASS", "=", "demo-only", "boot"), "demo-only"),
        (("env", "JWT=demo-only", "boot"), "demo-only"),
    ],
)
def test_blinded_payload_rejects_credential_bearing_options(commands: tuple[str, ...], secret: str) -> None:
    base = readiness.blinded_arm_payload(fixture_receipt())
    for field in ("boot", "doctor", "reset"):
        if field == "reset":
            arm = fixture_receipt(CLAUDE, reset=replace(fixture_receipt(CLAUDE).reset, commands=commands))
        else:
            arm = fixture_receipt(CLAUDE, **{field: CommandCheck(commands=commands, healthy=True)})
        _assert_blinding_violation(
            readiness.blinded_arm_payload,
            arm,
            expected_provider=CLAUDE,
            secrets=(secret,),
        )
        _assert_blinding_violation(
            readiness.assert_blinded_payload,
            {**base, field: list(commands)},
            expected_provider=CURSOR,
            provider=CURSOR,
            secrets=(secret,),
        )


@pytest.mark.parametrize(
    "secret",
    [
        "secret-answer-42",
        'quoted"secret',
        r"back\slash\secret",
        '"control_id":"clean-dashboard"',
    ],
    ids=["plain", "quoted", "backslash", "canonical-json"],
)
def test_blinded_payload_rejects_forbidden_values_verbatim(secret: str) -> None:
    if secret.startswith('"control_id"'):
        payload = readiness.blinded_arm_payload(fixture_receipt())
        _assert_blinding_violation(
            readiness.assert_blinded_payload,
            payload,
            forbidden_values=(secret,),
            expected_provider=CLAUDE,
            provider=CLAUDE,
            secrets=(secret,),
        )
    else:
        arm = fixture_receipt(CLAUDE, boot=CommandCheck(commands=(f"run {secret}",), healthy=True))
        _assert_blinding_violation(
            readiness.blinded_arm_payload,
            arm,
            forbidden_values=(secret,),
            expected_provider=CLAUDE,
            secrets=(secret,),
        )
        base = readiness.blinded_arm_payload(fixture_receipt())
        _assert_blinding_violation(
            readiness.assert_blinded_payload,
            {**base, "control": {**base["control"], "control_id": f"ctrl {secret}"}},
            forbidden_values={secret},
            expected_provider=CURSOR,
            provider=CURSOR,
            secrets=(secret,),
        )
        _assert_blinding_violation(
            readiness.assert_blinded_payload,
            {**base, "control": {**base["control"], "control_id": f"ctrl {secret}"}},
            forbidden_values=frozenset({secret}),
            expected_provider=CURSOR,
            provider=CURSOR,
            secrets=(secret,),
        )


@pytest.mark.parametrize(
    "bad_forbidden",
    ["secret", b"secret", [""], ["   "], [123], [None], {"secret": 1}],
    ids=["str", "bytes", "empty-entry", "blank-entry", "int-entry", "none-entry", "dict"],
)
def test_blinded_payload_rejects_malformed_forbidden_values(bad_forbidden: object) -> None:
    payload = readiness.blinded_arm_payload(fixture_receipt())
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        payload,
        forbidden_values=bad_forbidden,
        expected_provider=CLAUDE,
        provider=CLAUDE,
        secrets=("secret",),
    )


@pytest.mark.parametrize("bad_provider", ["other-cloud", None, 123, *_untrusted_tokens()], ids=range(10))
def test_blinded_payload_untrusted_provider_never_echoes(bad_provider: object) -> None:
    secret_list = (bad_provider,) if isinstance(bad_provider, str) else ()
    _assert_blinding_violation(
        readiness.assert_blinded_payload,
        {},
        expected_provider="unknown_provider",
        provider=bad_provider,
        secrets=secret_list,
    )


MIXED_REVISION = "a1b2c3d4" * 5
MIXED_FIXTURE_DIGEST = "0123456789abcdef" * 4
GROUPED_REVISION = "a1b2c3d4:" * 4 + "a1b2c3d4"
GROUPED_FIXTURE_DIGEST = ":".join(["0123456789abcdef"] * 4)


def _capable_report(target: str) -> PairReadinessReport:
    digests = {"revision": MIXED_REVISION, "fixture_digest": MIXED_FIXTURE_DIGEST}
    if target == "live":
        arms = [live_receipt(p, **digests) for p in PROVIDERS]
    else:
        arms = [fixture_receipt(p, env_manifest=manifest(p, origin="rehearsal"), **digests) for p in PROVIDERS]
    report = check(arms, target=target)
    assert report.capable is True
    return report


def _refused_report() -> PairReadinessReport:
    return PairReadinessReport(providers=PROVIDERS, refusals=(refusal("missing_field", "revision", CLAUDE),))


def _assert_safe_render(out: str) -> dict[str, object]:
    assert out == json.dumps(json.loads(out), sort_keys=True, separators=(",", ":"))
    assert redact(out) == out
    assert not readiness._PRIVATE_PATH.search(out)
    assert not readiness._UNGROUPED_HEX.search(out)
    assert not _HOME.search(out)
    return json.loads(out)


def _assert_unsafe_without_echo(report: object) -> None:
    with pytest.raises(ValueError) as caught:
        readiness.render_readiness(report)
    error = caught.value
    assert error.args == ("unsafe readiness report",)
    assert repr(error) == "ValueError('unsafe readiness report')"
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


@pytest.mark.parametrize("target", ["fixture", "live"])
def test_render_readiness_capable_reports_group_digests(target: str) -> None:
    out = readiness.render_readiness(_capable_report(target))

    assert "render_readiness" in readiness.__all__
    assert _assert_safe_render(out) == {
        "capable": True,
        "target": target,
        "live_qualified": target == "live",
        "pair_enabled": False,
        "launch_allowed": False,
        "gate_effect": "none",
        "default_launches": 0,
        "revision": GROUPED_REVISION,
        "fixture_digest": GROUPED_FIXTURE_DIGEST,
        "providers": list(PROVIDERS),
        "refusals": [],
    }
    assert '"pair_enabled":false,' in out and '"launch_allowed":false,' in out
    assert '"default_launches":0,' in out
    assert MIXED_REVISION not in out and MIXED_FIXTURE_DIGEST not in out


def test_render_readiness_renders_every_closed_refusal_template() -> None:
    refusals = tuple(
        readiness._refusal(code, field, provider)
        for code in sorted(readiness.REFUSAL_CODES)
        for field in [*sorted(readiness._KNOWN_FIELDS), "unknown_field"]
        for provider in [*readiness._KNOWN_PROVIDERS, "unknown_provider"]
    )

    out = readiness.render_readiness(PairReadinessReport(target="fixture", providers=PROVIDERS, refusals=refusals))

    rendered = _assert_safe_render(out)
    assert rendered["refusals"] == [dataclasses.asdict(item) for item in refusals]
    assert (rendered["capable"], rendered["revision"], rendered["fixture_digest"]) == (False, None, None)


def _echoing_str(token: str, value: str) -> str:
    echo = type("EchoStr", (str,), {"__format__": lambda self, spec: token, "__str__": lambda self: token})
    return echo(value)


@pytest.mark.parametrize("slot", ["field", "provider", "reason", "str-subclass-field", "str-subclass-provider"])
@pytest.mark.parametrize("token", _untrusted_tokens(), ids=range(7))
def test_render_readiness_rebuilds_tampered_refusals(token: str, slot: str) -> None:
    original = refusal("stale_receipt", "revision", CLAUDE)
    tampered = {
        "field": {"field": token},
        "provider": {"provider": token},
        "reason": {"reason": token},
        "str-subclass-field": {"field": _echoing_str(token, "revision")},
        "str-subclass-provider": {"provider": _echoing_str(token, CLAUDE)},
    }[slot]
    expected = readiness._refusal(
        "stale_receipt",
        "unknown_field" if "field" in slot else "revision",
        "unknown_provider" if "provider" in slot else CLAUDE,
    )
    report = PairReadinessReport(providers=PROVIDERS, refusals=(replace(original, **tampered),))

    out = readiness.render_readiness(report)

    assert token not in out
    assert _assert_safe_render(out)["refusals"] == [dataclasses.asdict(expected)]


class _ReportSubclass(PairReadinessReport):
    pass


_TOKEN = _untrusted_tokens()[0]
_MALFORMED_REPORTS = {
    "unknown-code": lambda: replace(_refused_report(), refusals=(ReadinessRefusal(_TOKEN, "revision", CLAUDE, "x"),)),
    "non-str-code": lambda: replace(_refused_report(), refusals=(ReadinessRefusal(7, "revision", CLAUDE, "x"),)),
    "none-code": lambda: replace(_refused_report(), refusals=(ReadinessRefusal(None, "revision", CLAUDE, "x"),)),
    "str-subclass-code": lambda: replace(
        _refused_report(), refusals=(ReadinessRefusal(_echoing_str(_TOKEN, "missing_field"), "revision", CLAUDE, "x"),)
    ),
    "non-refusal-item": lambda: replace(
        _refused_report(),
        refusals=(SimpleNamespace(code="missing_field", field="revision", provider=CLAUDE, reason=_TOKEN),),
    ),
    "refusals-list": lambda: replace(_refused_report(), refusals=list(_refused_report().refusals)),
    "capable-with-refusals": lambda: replace(_capable_report("live"), refusals=_refused_report().refusals),
    "refused-without-refusals": lambda: PairReadinessReport(),
    "live-qualified-mismatch": lambda: replace(_capable_report("live"), live_qualified=False),
    "fixture-live-qualified": lambda: replace(_capable_report("fixture"), live_qualified=True),
    "non-bool-capable": lambda: replace(_capable_report("live"), capable=1),
    "non-bool-live-qualified": lambda: replace(_capable_report("live"), live_qualified=1),
    "unknown-target": lambda: replace(_capable_report("fixture"), target="staging"),
    "str-subclass-target": lambda: replace(_capable_report("live"), target=_echoing_str(_TOKEN, "live")),
    "untrial-provider": lambda: replace(_refused_report(), providers=("local-docker",)),
    "token-provider": lambda: replace(_refused_report(), providers=(_TOKEN,)),
    "duplicate-provider": lambda: replace(_refused_report(), providers=(CLAUDE, CLAUDE)),
    "providers-list": lambda: replace(_capable_report("live"), providers=list(PROVIDERS)),
    "capable-missing-provider": lambda: replace(_capable_report("live"), providers=(CLAUDE,)),
    "uppercase-revision": lambda: replace(_capable_report("live"), revision=MIXED_REVISION.upper()),
    "short-fixture-digest": lambda: replace(_capable_report("live"), fixture_digest=MIXED_FIXTURE_DIGEST[:-1]),
    "path-revision": lambda: replace(_capable_report("live"), revision="/home/x"),
    "token-fixture-digest": lambda: replace(_capable_report("live"), fixture_digest=_TOKEN),
    "pre-grouped-revision": lambda: replace(_capable_report("live"), revision=GROUPED_REVISION),
    "digest-on-refused": lambda: replace(_refused_report(), revision=MIXED_REVISION),
    "capable-missing-digest": lambda: replace(_capable_report("live"), fixture_digest=None),
    "dict": lambda: dataclasses.asdict(_capable_report("live")),
    "namespace": lambda: SimpleNamespace(**vars(_capable_report("live"))),
    "subclass": lambda: _ReportSubclass(**vars(_capable_report("live"))),
}


@pytest.mark.parametrize("build", _MALFORMED_REPORTS.values(), ids=_MALFORMED_REPORTS.keys())
def test_render_readiness_refuses_malformed_input_without_echo(build) -> None:
    _assert_unsafe_without_echo(build())


@pytest.mark.parametrize("forge", ["replace", "setattr"])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("pair_enabled", True),
        ("pair_enabled", 1),
        ("pair_enabled", None),
        ("launch_allowed", True),
        ("launch_allowed", 1),
        ("gate_effect", "block"),
        ("gate_effect", "merge"),
        ("gate_effect", "None"),
        ("gate_effect", ""),
        ("gate_effect", _echoing_str(_TOKEN, "none")),
        ("default_launches", 1),
        ("default_launches", -1),
        ("default_launches", True),
        ("default_launches", False),
        ("default_launches", 0.0),
        ("default_launches", "0"),
    ],
)
def test_render_readiness_refuses_forged_authority(name: str, value: object, forge: str) -> None:
    report = _capable_report("live")
    if forge == "replace":
        report = replace(report, **{name: value})
    else:
        object.__setattr__(report, name, value)

    _assert_unsafe_without_echo(report)


_UNSAFE_REPORTS = {
    **_MALFORMED_REPORTS,
    "forged-default-launches": lambda: replace(_capable_report("live"), default_launches=_TOKEN),
    "forged-pair-enabled": lambda: replace(_capable_report("live"), pair_enabled=True),
}


@pytest.mark.parametrize("build", _UNSAFE_REPORTS.values(), ids=_UNSAFE_REPORTS.keys())
def test_render_readiness_refusal_hides_active_exception(build) -> None:
    report = build()
    try:
        int(_TOKEN)
    except ValueError:
        _assert_unsafe_without_echo(report)


@pytest.mark.parametrize("name", ["code", "field", "provider", "reason"])
def test_render_readiness_handles_missing_refusal_attribute(name: str) -> None:
    report = _refused_report()
    object.__delattr__(report.refusals[0], name)

    if name == "code":
        _assert_unsafe_without_echo(report)
        return
    out = readiness.render_readiness(report)
    expected = readiness._refusal(
        "missing_field",
        "unknown_field" if name == "field" else "revision",
        "unknown_provider" if name == "provider" else CLAUDE,
    )
    assert _assert_safe_render(out)["refusals"] == [dataclasses.asdict(expected)]


ROOT = Path(__file__).resolve().parents[1]
READINESS_MODULE = ROOT / "lib/qa_trial_readiness.py"
AUTHORITY_FIELDS = {"pair_enabled", "launch_allowed", "gate_effect", "default_launches"}


def _imports(tree: ast.Module, path: Path) -> set[str]:
    package = ".".join(path.parent.relative_to(ROOT).parts)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            imports.add(module)
            imports.update(f"{module}.{alias.name}" for alias in node.names)
    return imports


def test_readiness_module_import_boundary() -> None:
    forbidden = {
        "lib.dispatcher", "lib.dispatch", "lib.qa_cloud", "lib.qa_runners", "lib.qa_provider_eval",
        "lib.qa_trial_profiles", "lib.qa_mixed_policy", "lib.waiter", "lib.job_run", "lib.rule_engine",
    }
    for name in forbidden:
        path = ROOT.joinpath(*name.split("."))
        assert path.with_suffix(".py").is_file() or (path / "__init__.py").is_file(), name

    imported = _imports(ast.parse(READINESS_MODULE.read_text()), READINESS_MODULE)
    for name in forbidden | {"subprocess"}:
        assert not {item for item in imported if item == name or item.startswith(name + ".")}


def test_no_production_code_grants_readiness_authority() -> None:
    violations = []
    checked_fields = set()
    for path in [*(ROOT / "lib").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]:
        source = path.read_text()
        if "qa_trial_readiness" not in source and "PairReadinessReport" not in source:
            continue
        tree = ast.parse(source, filename=str(path))
        uses_readiness = path == READINESS_MODULE or "lib.qa_trial_readiness" in _imports(tree, path)
        validator = set()
        if path == READINESS_MODULE:
            for function in tree.body:
                if isinstance(function, ast.FunctionDef) and function.name == "_consistent_report":
                    for statement in function.body:
                        validator.update(ast.walk(statement))

        aliases = {node.asname: node.name for node in ast.walk(tree) if isinstance(node, ast.alias) and node.asname}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and uses_readiness and node.attr in AUTHORITY_FIELDS:
                if node in validator and isinstance(node.ctx, ast.Load):
                    checked_fields.add(node.attr)
                else:
                    violations.append((path.relative_to(ROOT), node.lineno, node.attr))
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                name = aliases.get(node.func.id, node.func.id)
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            else:
                continue
            if name == "PairReadinessReport" or (uses_readiness and name == "replace"):
                for keyword in node.keywords:
                    if keyword.arg in AUTHORITY_FIELDS:
                        violations.append((path.relative_to(ROOT), node.lineno, keyword.arg))
            if uses_readiness and name in {"setattr", "__setattr__"} and len(node.args) >= 2:
                field = node.args[1]
                if isinstance(field, ast.Constant) and field.value in AUTHORITY_FIELDS:
                    violations.append((path.relative_to(ROOT), node.lineno, field.value))

    assert checked_fields == AUTHORITY_FIELDS
    assert not violations


def test_demonstrated_pair_renders_ready_without_authority(tmp_path: Path) -> None:
    receipts, _ = _demonstrate_pair(tmp_path)
    roots = [
        getattr(arm.paths, field)
        for arm in receipts.values()
        for field in ("workspace_root", "datastore_root", "evidence_root")
    ]
    forbidden = [*PROVIDERS, *roots]
    inboxes: dict[str, list[str]] = {provider: [] for provider in PROVIDERS}
    for provider, arm in receipts.items():
        payload = readiness.blinded_arm_payload(arm, forbidden_values=forbidden)
        validated = readiness.assert_blinded_payload(payload, forbidden_values=forbidden, provider=provider)
        inboxes[provider].append(_canonical_json(validated))

    (delivered,) = inboxes[CLAUDE]
    assert redact(delivered) == delivered
    assert inboxes[CURSOR] == [delivered]
    for private in (*forbidden, str(tmp_path), "env_manifest", "recorded_at"):
        assert private not in delivered

    fixture = readiness.render_readiness(check(receipts, target="fixture"))
    live = readiness.render_readiness(check(receipts))
    for out in (fixture, live):
        for private in (str(tmp_path), *roots, DEMO_REVISION, DEMO_FIXTURE_DIGEST):
            assert private not in out

    shared = {
        "providers": list(PROVIDERS),
        "live_qualified": False,
        "pair_enabled": False,
        "launch_allowed": False,
        "gate_effect": "none",
        "default_launches": 0,
    }
    assignment = json.loads(delivered)
    rendered = _assert_safe_render(fixture)
    assert rendered["revision"] == assignment["revision"]
    assert rendered["fixture_digest"] == assignment["fixture_digest"]
    assert rendered == {
        **shared,
        "target": "fixture",
        "capable": True,
        "revision": bytes.fromhex(DEMO_REVISION).hex(":", 4),
        "fixture_digest": bytes.fromhex(DEMO_FIXTURE_DIGEST).hex(":", 8),
        "refusals": [],
    }
    assert _assert_safe_render(live) == {
        **shared,
        "target": "live",
        "capable": False,
        "revision": None,
        "fixture_digest": None,
        "refusals": [
            dataclasses.asdict(refusal(SIMULATED, field, provider))
            for provider in PROVIDERS
            for field in ("origin", "env_manifest.origin")
        ],
    }


def test_readiness_doc_lists_every_refusal_code() -> None:
    doc = (ROOT / "docs/architecture/qa-trial-readiness.md").read_text()
    names = {"render_readiness", "check_pair_readiness", "blinded_arm_payload", "assert_blinded_payload"}
    for name in readiness.REFUSAL_CODES | names | AUTHORITY_FIELDS:
        assert f"`{name}`" in doc


GEMINI = "gemini-trial"
NEON = NEON_PAIR.providers


def neon_receipts(**changes) -> dict[str, ArmReadinessReceipt]:
    return {provider: live_receipt(provider, **changes.get(provider, {})) for provider in NEON}


@pytest.mark.parametrize(
    ("receipts", "kwargs", "expected"),
    [
        ({CLAUDE: live_receipt(CLAUDE)}, {}, [("missing_field", "receipts", GEMINI)]),
        ({GEMINI: live_receipt(GEMINI)}, {}, [("missing_field", "receipts", CLAUDE)]),
        (neon_receipts(**{GEMINI: {"service_ready": False}}), {}, [("unhealthy_check", "service_ready", GEMINI)]),
        (
            {CLAUDE: live_receipt(CLAUDE), CURSOR: live_receipt(CURSOR)},
            {},
            [("invalid_provider", "receipts", CURSOR), ("missing_field", "receipts", GEMINI)],
        ),
        (neon_receipts(**{GEMINI: {"fixture_digest": "e" * 64}}), {}, [("field_mismatch", "fixture_digest", "pair")]),
        (
            neon_receipts(),
            {"pair": CLEAN_PAIR},
            [("invalid_provider", "receipts", GEMINI), ("missing_field", "receipts", CURSOR)],
        ),
        (neon_receipts(), {"pair": TrialPair("claude-gemini-neon-clean-v2", NEON)}, [("invalid_field", "pair", "pair")]),
        (neon_receipts(), {"pair": TrialPair(CLEAN_PAIR.pair_id, NEON)}, [("invalid_field", "pair", "pair")]),
        (neon_receipts(), {"pair": NEON_PAIR.pair_id}, [("invalid_field", "pair", "pair")]),
        (neon_receipts(), {"expected_providers": PROVIDERS}, [("invalid_field", "expected_providers", "pair")]),
    ],
    ids=[
        "missing-gemini",
        "missing-claude",
        "unhealthy-gemini",
        "cursor-in-gemini-slot",
        "fixture-digest-mismatch",
        "clean-pair-default",
        "unregistered-pair",
        "forged-pair",
        "pair-id-string",
        "clean-providers-under-neon",
    ],
)
def test_neon_pair_readiness_requires_both_neon_receipts(receipts, kwargs, expected) -> None:
    kwargs.setdefault("pair", NEON_PAIR)
    report = check(receipts, **kwargs)

    assert (report.capable, report.live_qualified, report.revision, report.fixture_digest) == (False, False, None, None)
    assert report.refusals == tuple(refusal(*item) for item in expected)
    readiness.render_readiness(report)


def test_neon_pair_qualifies_with_both_live_receipts() -> None:
    report = check(list(neon_receipts().values()), pair=NEON_PAIR)

    assert (report.capable, report.live_qualified, report.refusals) == (True, True, ())
    assert (report.providers, report.pair) == (NEON, "claude-gemini-neon-clean-v1")
    rendered = _assert_safe_render(readiness.render_readiness(report))
    assert rendered["pair"] == "claude-gemini-neon-clean-v1"
    assert rendered["providers"] == list(NEON)
    assert (rendered["pair_enabled"], rendered["launch_allowed"], rendered["default_launches"]) == (False, False, 0)
    assert check(neon_receipts(), pair=NEON_PAIR, expected_providers=(GEMINI, CLAUDE)).providers == (GEMINI, CLAUDE)


def _neon_capable_report() -> PairReadinessReport:
    report = check(neon_receipts(), pair=NEON_PAIR)
    assert report.capable is True
    return report


_UNREGISTERED_PAIR_REPORTS = {
    "cursor-and-gemini": lambda: replace(_refused_report(), providers=(CURSOR, GEMINI)),
    "clean-tag-neon-providers": lambda: replace(_neon_capable_report(), pair=CLEAN_PAIR.pair_id),
    "clean-tag-gemini-refused": lambda: replace(_refused_report(), providers=(GEMINI,)),
    "neon-tag-clean-providers": lambda: replace(_capable_report("live"), pair=NEON_PAIR.pair_id),
    "neon-capable-missing-arm": lambda: replace(_neon_capable_report(), providers=(CLAUDE,)),
    "unknown-pair": lambda: replace(_refused_report(), pair=_TOKEN),
    "v2-pair": lambda: replace(_neon_capable_report(), pair="claude-gemini-neon-clean-v2"),
    "non-str-pair": lambda: replace(_capable_report("live"), pair=NEON_PAIR),
    "str-subclass-pair": lambda: replace(_capable_report("live"), pair=_echoing_str(_TOKEN, CLEAN_PAIR.pair_id)),
}


@pytest.mark.parametrize("build", _UNREGISTERED_PAIR_REPORTS.values(), ids=_UNREGISTERED_PAIR_REPORTS.keys())
def test_readiness_report_providers_match_one_registered_pair(build) -> None:
    _assert_unsafe_without_echo(build())


def test_refused_neon_report_renders_its_pair() -> None:
    report = replace(_refused_report(), providers=(GEMINI,), pair=NEON_PAIR.pair_id)
    assert _assert_safe_render(readiness.render_readiness(report))["pair"] == NEON_PAIR.pair_id


_CLEAN_LIVE_RENDER = (
    '{"capable":true,"default_launches":0,"fixture_digest":"cccccccccccccccc:cccccccccccccccc:cccccccccccccccc:'
    'cccccccccccccccc","gate_effect":"none","launch_allowed":false,"live_qualified":true,"pair_enabled":false,'
    '"providers":["claude-cloud","cursor-cloud"],"refusals":[],"revision":"bbbbbbbb:bbbbbbbb:bbbbbbbb:bbbbbbbb:'
    'bbbbbbbb","target":"live"}'
)
_CLEAN_FIXTURE_RENDER = (
    '{"capable":true,"default_launches":0,"fixture_digest":"cccccccccccccccc:cccccccccccccccc:cccccccccccccccc:'
    'cccccccccccccccc","gate_effect":"none","launch_allowed":false,"live_qualified":false,"pair_enabled":false,'
    '"providers":["claude-cloud","cursor-cloud"],"refusals":[],"revision":"bbbbbbbb:bbbbbbbb:bbbbbbbb:bbbbbbbb:'
    'bbbbbbbb","target":"fixture"}'
)
_CLEAN_REFUSED_RENDER = (
    '{"capable":false,"default_launches":0,"fixture_digest":null,"gate_effect":"none","launch_allowed":false,'
    '"live_qualified":false,"pair_enabled":false,"providers":["claude-cloud"],"refusals":[{"code":"missing_field",'
    '"field":"receipts","provider":"cursor-cloud","reason":"cursor-cloud: receipts is missing"}],"revision":null,'
    '"target":"live"}'
)


@pytest.mark.parametrize(
    ("receipts", "target", "expected"),
    [
        (lambda: [live_receipt(p) for p in PROVIDERS], "live", _CLEAN_LIVE_RENDER),
        (fixture_pair, "fixture", _CLEAN_FIXTURE_RENDER),
        (lambda: {CLAUDE: live_receipt(CLAUDE)}, "live", _CLEAN_REFUSED_RENDER),
    ],
    ids=["capable-live", "capable-fixture", "refused"],
)
def test_original_readiness_render_unchanged(receipts, target, expected) -> None:
    report = check(receipts(), target=target)

    assert report == check(receipts(), target=target, pair=CLEAN_PAIR)
    assert readiness.render_readiness(report) == expected
