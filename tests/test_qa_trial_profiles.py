from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import urllib.request

import pytest

from lib.qa_runners import AgentInfo, Lane, LaunchFailed
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import DEFAULT_KEY_ENV, CursorCloudConfig, CursorCloudRunner
from lib.qa_trial_limits import TRIAL_PROVIDERS
from lib.qa_trial_profiles import (
    BINDING_REFUSAL_CODES,
    RECEIPT_REFUSAL_CODES,
    AdvertisedModel,
    BoundProfile,
    Capabilities,
    ExecutionReceipt,
    ProfileBinding,
    ProfileReport,
    ProfileRequest,
    ProfileVerdict,
    ProviderCoverage,
    bind_profile,
    claude_capabilities,
    claude_receipt,
    classify_profile,
    cursor_capabilities,
    cursor_receipt,
    environment_fingerprint,
    expressible_profiles,
    lane_for,
    profile_report,
    qualify_attempt,
)
from lib.qa_trial_readiness import PairReadinessReport, ReadinessRefusal
from tests.cursor_api_fake import RECORDED_ENV_ID, CursorApiFake


FAST = {"id": "fast", "value": "true"}
COMPOSER = {
    "id": "composer-2",
    "displayName": "Composer 2",
    "aliases": ["composer-latest", "composer"],
    "parameters": [{"id": "fast", "values": [{"value": "false"}, {"value": "true"}]}],
    "variants": [
        {"params": [FAST], "displayName": "Composer 2", "isDefault": True},
        {"params": [{"id": "fast", "value": "false"}], "displayName": "Composer 2"},
    ],
}
CURSOR_MODELS_REPLY = {
    "items": [
        COMPOSER,
        {"id": "claude-4-sonnet-thinking", "variants": [{"params": [], "isDefault": True}]},
        {"id": "gemini-2.5-pro"},
        {"id": "auto"},
    ]
}
CLAUDE_MODELS_REPLY = {
    "data": [
        {"type": "model", "id": "claude-opus-4-1-20250805", "display_name": "Claude Opus 4.1"},
        {"type": "model", "id": "claude-sonnet-4-20250514", "display_name": "Claude Sonnet 4"},
    ],
    "has_more": False,
}
PINS = {"cursor-cloud": "claude-4-sonnet-thinking", "claude-cloud": "claude-sonnet-4-20250514"}
ALIASES = {"cursor-cloud": "auto", "claude-cloud": "sonnet"}
ENVIRONMENTS = {"cursor-cloud": "factory", "claude-cloud": "factory-qa"}
READY = PairReadinessReport(capable=True, providers=TRIAL_PROVIDERS)


def _fingerprint(provider: str) -> str:
    return environment_fingerprint(provider, ENVIRONMENTS[provider])


def _request(provider: str, model: str | None, effort: str | None = None) -> ProfileRequest:
    return ProfileRequest(provider, model, effort, _fingerprint(provider))


def _lane(bound: BoundProfile | None, environment_name: str | None = None) -> Lane:
    return lane_for(
        bound,
        lane_id="lane-1",
        brief="Run the journey.",
        repo="acme/app",
        base_ref="main",
        environment_name=environment_name or ENVIRONMENTS["cursor-cloud" if bound is None else bound.provider],
    )


def _cursor_runner(fake: CursorApiFake, work_root: Path) -> CursorCloudRunner:
    config = CursorCloudConfig(
        api_base=fake.base_url, key_env=DEFAULT_KEY_ENV, timeout_seconds=2.0, work_root=work_root
    )
    return CursorCloudRunner(config, environ={DEFAULT_KEY_ENV: "test-cursor-key"})


def _cursor_advertised(fake: CursorApiFake) -> Capabilities | None:
    fake.queue_response(200, CURSOR_MODELS_REPLY)
    req = urllib.request.Request(f"{fake.base_url}/v1/models", headers={"Authorization": "Bearer test-cursor-key"})
    with urllib.request.urlopen(req, timeout=2.0) as response:
        return cursor_capabilities(json.loads(response.read()))


def _capabilities(provider: str) -> Capabilities | None:
    if provider == "cursor-cloud":
        return cursor_capabilities(CURSOR_MODELS_REPLY)
    return claude_capabilities(CLAUDE_MODELS_REPLY)


def _agent_launches(fake: CursorApiFake) -> list[object]:
    return [req for req in fake.requests if req.method == "POST" and req.path == "/v1/agents"]


def test_cursor_pin_binds_and_launch_sends_exact_model(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        binding = bind_profile(_request("cursor-cloud", PINS["cursor-cloud"]), _cursor_advertised(fake), READY)
        assert binding.refusals == ()
        assert binding.profile is not None
        assert (binding.profile.model_kind, binding.profile.effort_kind) == ("pin", "omitted")

        _cursor_runner(fake, tmp_path).launch(_lane(binding.profile))

        (launch,) = _agent_launches(fake)
        assert launch.json_body["model"] == {"id": "claude-4-sonnet-thinking"}


def test_claude_pin_binds_and_argv_carries_exact_model(tmp_path: Path) -> None:
    binding = bind_profile(_request("claude-cloud", PINS["claude-cloud"]), _capabilities("claude-cloud"), READY)
    assert binding.profile is not None
    assert (binding.profile.model_kind, binding.profile.effort_kind) == ("pin", "omitted")

    runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=None, work_root=tmp_path), environ={})
    argv = runner.build_launch_argv(_lane(binding.profile), cli_environment=ENVIRONMENTS["claude-cloud"])

    assert argv[argv.index("--model") + 1] == "claude-sonnet-4-20250514"


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_default_alias_and_omitted_effort_are_distinguishable_from_pin(provider: str) -> None:
    capabilities = _capabilities(provider)
    kinds = {}
    for label, model in (("pin", PINS[provider]), ("alias", ALIASES[provider]), ("default", None)):
        profile = bind_profile(_request(provider, model), capabilities, READY).profile
        assert profile is not None
        assert profile.model == model
        status = "exact" if label == "pin" else "unknown"
        assert classify_profile(_request(provider, model), capabilities) == (status, None)
        assert _lane(profile).model_params == ()
        kinds[label] = (profile.model_kind, profile.effort_kind)

    assert kinds == {
        "pin": ("pin", "omitted"),
        "alias": ("alias", "omitted"),
        "default": ("provider_default", "omitted"),
    }
    assert _lane(bind_profile(_request(provider, None), capabilities, READY).profile).model is None


def test_cursor_v1_items_reply_binds_exact_id_as_pin() -> None:
    reply = {
        "items": [
            {
                "id": "claude-4.6-sonnet-thinking",
                "displayName": "Claude 4.6 Sonnet (Thinking)",
                "variants": [{"params": [], "displayName": "Claude 4.6 Sonnet (Thinking)", "isDefault": True}],
            }
        ]
    }
    with CursorApiFake() as fake:
        fake.queue_response(200, reply)
        req = urllib.request.Request(f"{fake.base_url}/v1/models", headers={"Authorization": "Bearer test-cursor-key"})
        with urllib.request.urlopen(req, timeout=2.0) as response:
            capabilities = cursor_capabilities(json.loads(response.read()))

    binding = bind_profile(_request("cursor-cloud", "claude-4.6-sonnet-thinking"), capabilities, READY)

    assert binding.refusals == ()
    assert binding.profile is not None
    assert (binding.profile.model, binding.profile.model_kind, binding.profile.effort_kind) == (
        "claude-4.6-sonnet-thinking",
        "pin",
        "omitted",
    )


def test_advertised_variant_reaches_launch_unchanged(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        request = _request("cursor-cloud", "composer-2", "fast=true")
        binding = bind_profile(request, _cursor_advertised(fake), READY)
        assert binding.refusals == ()
        assert binding.profile is not None
        assert binding.profile.effort_kind == "pin"
        _cursor_runner(fake, tmp_path).launch(_lane(binding.profile))
        (launch,) = _agent_launches(fake)
        assert launch.json_body["model"] == {"id": "composer-2", "params": [{"id": "fast", "value": "true"}]}


def test_expressible_profiles_lists_only_advertised_pairs() -> None:
    assert expressible_profiles(_capabilities("cursor-cloud")) == (
        ("composer-2", None),
        ("composer-2", "fast=true"),
        ("composer-2", "fast=false"),
        ("claude-4-sonnet-thinking", None),
        ("gemini-2.5-pro", None),
    )
    assert expressible_profiles(_capabilities("claude-cloud")) == (
        ("claude-opus-4-1-20250805", None),
        ("claude-sonnet-4-20250514", None),
    )


@pytest.mark.parametrize(
    ("provider", "model", "effort", "status", "code"),
    [
        ("cursor-cloud", "composer-2", None, "exact", None),
        ("cursor-cloud", "composer-2", "fast=true", "exact", None),
        ("cursor-cloud", "composer-2", "fast=true,fast=false", "unsupported", "unsupported_effort"),
        ("cursor-cloud", "composer-2", "fast", "unsupported", "unsupported_effort"),
        ("cursor-cloud", "composer-2", "high", "unsupported", "unsupported_effort"),
        ("cursor-cloud", PINS["cursor-cloud"], "fast=true", "unsupported", "unsupported_effort"),
        ("cursor-cloud", "gemini-2.5-pro", "fast=true", "unknown", "unknown_effort"),
        ("cursor-cloud", "composer-latest", "fast=true", "unknown", "unknown_effort"),
        ("cursor-cloud", "auto", "fast=true", "unknown", "unknown_effort"),
        ("cursor-cloud", None, "fast=true", "unknown", "unknown_effort"),
        ("cursor-cloud", "missing", None, "unsupported", "unsupported_model"),
        ("claude-cloud", PINS["claude-cloud"], None, "exact", None),
        ("claude-cloud", PINS["claude-cloud"], "high", "unknown", "unknown_effort"),
        ("claude-cloud", "sonnet", "high", "unknown", "unknown_effort"),
        ("claude-cloud", None, "high", "unknown", "unknown_effort"),
        ("claude-cloud", "missing", None, "unsupported", "unsupported_model"),
    ],
)
def test_classify_profile_exact_unsupported_unknown(
    provider: str, model: str | None, effort: str | None, status: str, code: str | None, tmp_path: Path
) -> None:
    request = _request(provider, model, effort)
    capabilities = _capabilities(provider)
    classification, refusal = classify_profile(request, capabilities)
    assert classification == status
    binding = bind_profile(request, capabilities, READY)
    if code is None:
        assert refusal is None and binding.profile is not None
        assert (binding.profile.model, binding.profile.effort) == (model, effort)
        return
    assert binding.profile is None and binding.refusals == (refusal,)
    field = "model" if code == "unsupported_model" else "effort"
    assert (refusal.code, refusal.provider, refusal.field) == (code, provider, field)
    if provider == "claude-cloud":
        runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=None, work_root=tmp_path), environ={})
        with pytest.raises(TypeError):
            runner.build_launch_argv(_lane(binding.profile))
        return
    with CursorApiFake() as fake:
        with pytest.raises(TypeError):
            _cursor_runner(fake, tmp_path).launch(_lane(binding.profile))
        assert fake.requests == []


def test_cursor_alias_binds_only_when_advertised() -> None:
    capabilities = cursor_capabilities({"items": [COMPOSER]})
    assert bind_profile(_request("cursor-cloud", "composer-latest"), capabilities, READY).profile.model_kind == "alias"
    binding = bind_profile(_request("cursor-cloud", "auto"), capabilities, READY)
    assert binding.profile is None
    assert [r.code for r in binding.refusals] == ["unsupported_model"]


def test_only_complete_safe_combinations_are_advertised() -> None:
    other = {"id": "a", "value": "1"}
    variants = [
        {"params": params} for params in (
            [FAST, other], [FAST, FAST], [FAST, {"id": "fast", "value": "false"}],
            [FAST, {}], [FAST, None], [{"id": "fast", "value": True}], [{"id": "fast", "value": "/unsafe"}],
            [{"id": "a", "value": "1,fast=true"}], None, "fast=true",
        )
    ]
    capabilities = cursor_capabilities({"items": [{"id": "synthetic", "variants": variants}]})
    assert expressible_profiles(capabilities) == (("synthetic", None), ("synthetic", "a=1,fast=true"))
    profile = bind_profile(_request("cursor-cloud", "synthetic", "a=1,fast=true"), capabilities, READY).profile
    assert _lane(profile).model_params == (("a", "1"), ("fast", "true"))
    for effort in ("a=1", "fast=true", "fast=true,a=1", "a=1,fast=false"):
        assert bind_profile(_request("cursor-cloud", "synthetic", effort), capabilities, READY).profile is None
    with pytest.raises(ValueError):
        _lane(dataclasses.replace(profile, params=()))


def test_parameter_options_alone_cannot_authorize_a_variant() -> None:
    limited = {**COMPOSER, "variants": COMPOSER["variants"][:1]}
    capabilities = cursor_capabilities({"items": [limited]})
    binding = bind_profile(_request("cursor-cloud", "composer-2", "fast=false"), capabilities, READY)
    assert binding.profile is None
    assert [r.code for r in binding.refusals] == ["unsupported_effort"]


def test_claude_effort_is_unknown_and_never_reaches_argv(tmp_path: Path) -> None:
    model = PINS["claude-cloud"]
    capabilities = Capabilities("claude-cloud", (AdvertisedModel(model, ("high",), True),), frozenset())
    assert expressible_profiles(capabilities) == ((model, None),)
    binding = bind_profile(_request("claude-cloud", model, "high"), capabilities, READY)
    assert binding.profile is None
    assert [r.code for r in binding.refusals] == ["unknown_effort"]
    bound = _bound("claude-cloud", model)
    params = (("fast", "true"),)
    with pytest.raises(ValueError):
        _lane(dataclasses.replace(bound, effort="fast=true", effort_kind="pin", params=params))
    runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=None, work_root=tmp_path), environ={})
    with pytest.raises(LaunchFailed, match="model_params"):
        runner.build_launch_argv(dataclasses.replace(_lane(bound), model_params=params))


@pytest.mark.parametrize(
    "readiness",
    [
        PairReadinessReport(),
        PairReadinessReport(capable=True, providers=("claude-cloud",)),
        {"capable": True, "providers": TRIAL_PROVIDERS},
        None,
    ],
)
def test_binding_requires_capable_readiness(readiness: object) -> None:
    binding = bind_profile(_request("cursor-cloud", PINS["cursor-cloud"]), _capabilities("cursor-cloud"), readiness)

    assert binding.profile is None
    assert [(r.code, r.field) for r in binding.refusals] == [("readiness_not_capable", "readiness")]


@pytest.mark.parametrize(
    "reply",
    [
        None,
        {},
        {"items": []},
        {"items": "o3"},
        {"items": [{"id": "o3"}, {"id": 7}]},
        {"items": [{"id": "o3"}, "gemini-2.5-pro"]},
        {"items": [{"id": "../etc"}]},
        {"items": [COMPOSER, {"id": "composer-2"}]},
        {"models": ["o3"]},
        {"data": [{"id": "o3"}]},
    ],
)
def test_malformed_cursor_reply_advertises_nothing(reply: object) -> None:
    capabilities = cursor_capabilities(reply)

    binding = bind_profile(_request("cursor-cloud", None), capabilities, READY)

    assert capabilities is None
    assert expressible_profiles(capabilities) == ()
    assert classify_profile(_request("cursor-cloud", "composer-2", "fast=true"), capabilities) == (
        "unknown", binding.refusals[0]
    )
    assert [(r.code, r.field) for r in binding.refusals] == [("invalid_field", "capabilities")]


def test_capabilities_for_the_other_provider_are_refused() -> None:
    binding = bind_profile(_request("claude-cloud", None), _capabilities("cursor-cloud"), READY)

    assert [(r.code, r.field, r.provider) for r in binding.refusals] == [
        ("invalid_field", "capabilities", "claude-cloud")
    ]


def test_lane_refuses_an_environment_other_than_the_bound_one() -> None:
    profile = bind_profile(_request("cursor-cloud", None), _capabilities("cursor-cloud"), READY).profile

    with pytest.raises(ValueError):
        lane_for(profile, lane_id="l", brief="b", repo="acme/app", base_ref="main", environment_name="other-env")


def test_binding_refusal_reasons_are_bounded() -> None:
    hostile_model = "sk-ant-api03-SECRETSECRETSECRET"
    hostile_payload = {"items": [{"id": "/home/alice/.credentials"}, {"id": "acct_12345@example.com"}]}
    hostile_provider = "/home/alice/acct_12345@example.com"
    cases = [
        bind_profile(_request("cursor-cloud", hostile_model), _capabilities("cursor-cloud"), READY),
        bind_profile(
            _request("claude-cloud", PINS["claude-cloud"], "max-eff-/root/x"), _capabilities("claude-cloud"), READY
        ),
        bind_profile(_request("cursor-cloud", "composer-2", "fast=/home/alice"), _capabilities("cursor-cloud"), READY),
        bind_profile(
            _request("cursor-cloud", "composer-2", "/home/alice/effort"), cursor_capabilities(hostile_payload), None
        ),
        bind_profile(ProfileRequest(hostile_provider, "../../etc/passwd", 3, "/home/alice"), hostile_payload, READY),
        bind_profile(hostile_payload, None, None),
    ]
    refusals = [refusal for binding in cases for refusal in binding.refusals]

    assert {refusal.code for refusal in refusals} == BINDING_REFUSAL_CODES
    rendered = json.dumps([dataclasses.asdict(refusal) for refusal in refusals]) + repr(refusals)
    leaks = ("sk-ant", "SECRET", "/home", "/root", "alice", "acct_12345", "example", "passwd", "credentials", "max-eff")
    for leaked in leaks:
        assert leaked not in rendered
    for refusal in refusals:
        assert refusal.provider in (*TRIAL_PROVIDERS, "unknown_provider")
        assert refusal.reason.startswith(f"{refusal.provider}: {refusal.field} ")


def _bound(provider: str = "cursor-cloud", model: str | None = "composer-2", effort: str | None = None) -> BoundProfile:
    profile = bind_profile(_request(provider, model, effort), _capabilities(provider), READY).profile
    assert profile is not None
    return profile


def _receipt(bound: BoundProfile, **changes: object) -> ExecutionReceipt:
    receipt = ExecutionReceipt(
        "independent", "attempt-1", bound.provider, bound.environment_fingerprint, bound.model, bound.effort, 115
    )
    return dataclasses.replace(receipt, **changes)


def _qualify(bound: BoundProfile, *receipts: object, returned: bool = True) -> ProfileVerdict:
    return qualify_attempt(bound, "attempt-1", 100, returned, receipts, now=120, max_age_seconds=10)


@pytest.mark.parametrize("source", ["provider", "independent"])
@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
def test_matching_receipt_qualifies_profile(provider: str, source: str) -> None:
    bound = _bound(provider, PINS[provider])
    verdict = _qualify(bound, _receipt(bound, source=source, recorded_at=110))

    assert verdict.refusals == ()
    assert verdict.platform_attributed and verdict.model_attributed
    assert verdict.provider == verdict.platform == provider
    assert verdict.counts_in_reliability


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"attempt_id": "attempt-2"}, "receipt_swapped"),
        ({"provider": "claude-cloud"}, "receipt_swapped"),
        ({"recorded_at": 99}, "receipt_stale"),
        ({"recorded_at": 109}, "receipt_stale"),
        ({"recorded_at": 121}, "receipt_stale"),
        ({"recorded_at": float("nan")}, "invalid_field"),
        ({"source": "requested"}, "invalid_field"),
        ({"environment_fingerprint": _fingerprint("claude-cloud")}, "environment_mismatch"),
        ({"model": "gemini-2.5-pro"}, "receipt_contradictory"),
        ({"effort": "high"}, "receipt_contradictory"),
    ],
)
def test_receipt_refusals(changes: dict[str, object], code: str) -> None:
    bound = _bound()
    bad = _receipt(bound, **changes)
    for receipts in [(bad,), (_receipt(bound), bad), (bad, _receipt(bound))]:
        verdict = _qualify(bound, *receipts)
        assert code in {r.code for r in verdict.refusals}
        assert not verdict.model_attributed and not verdict.platform_attributed
        assert verdict.counts_in_reliability


@pytest.mark.parametrize("returned", [True, False])
def test_returned_unattributed_run_stays_in_reliability_denominator(returned: bool) -> None:
    verdict = _qualify(_bound(), returned=returned)
    assert [r.code for r in verdict.refusals] == ["receipt_missing"]
    assert _qualify(_bound(), None, returned=returned) == verdict
    assert not verdict.model_attributed and not verdict.platform_attributed
    assert verdict.counts_in_reliability is verdict.returned is returned


def test_gemini_model_in_cursor_is_cursor_platform() -> None:
    bound = _bound(model="gemini-2.5-pro")
    verdict = _qualify(bound, _receipt(bound))
    assert verdict.model_attributed
    assert verdict.platform == "cursor-cloud"
    assert bound.environment_fingerprint == _fingerprint("cursor-cloud")


@pytest.mark.parametrize("model", ["auto", None])
def test_unpinned_model_only_attributes_platform(model: str | None) -> None:
    bound = _bound(model=model)
    receipt = _receipt(bound, model="o3")
    verdict = _qualify(bound, receipt)
    assert verdict.platform_attributed and not verdict.model_attributed


@pytest.mark.parametrize(
    ("field", "value"),
    [("environment_fingerprint", _fingerprint("claude-cloud")), ("model", "o3"), ("effort", "low")],
)
def test_receipts_must_agree_on_observed_settings(field: str, value: str) -> None:
    bound = _bound(model=None)
    receipt = _receipt(bound, model="gemini-2.5-pro")
    verdict = _qualify(bound, receipt, dataclasses.replace(receipt, **{field: value}))
    assert ("receipt_contradictory", field) in {(r.code, r.field) for r in verdict.refusals}
    assert not verdict.model_attributed and not verdict.platform_attributed


def test_one_receipt_must_attest_both_pins() -> None:
    bound = _bound(effort="fast=true")
    assert _qualify(bound, _receipt(bound)).model_attributed
    split = _qualify(bound, _receipt(bound, effort=None), _receipt(bound, model=None))
    assert split.platform_attributed and not split.model_attributed
    mismatch = _qualify(bound, _receipt(bound, effort="low"))
    assert not mismatch.model_attributed
    assert [r.field for r in mismatch.refusals] == ["effort"]


def test_variant_profile_needs_an_independent_matching_receipt() -> None:
    bound = _bound(effort="fast=true")
    agent = {
        "id": "attempt-1",
        "env": {"id": ENVIRONMENTS["cursor-cloud"]},
        "model": {"id": bound.model, "params": [FAST]},
    }
    provider = cursor_receipt(agent, "attempt-1", 115)
    assert provider is not None and provider.model is provider.effort is None
    default = _bound(model=None)
    uncredited = [
        _qualify(bound, provider),
        _qualify(bound, _receipt(bound, source="provider")),
        _qualify(dataclasses.replace(bound, params=()), _receipt(bound)),
        _qualify(bound, _receipt(bound, source="requested")),
        _qualify(default, _receipt(default, model=bound.model)),
        _qualify(bound),
        _qualify(bound, _receipt(bound, model="different")),
        _qualify(bound, _receipt(bound, effort="fast=false")),
        _qualify(bound, _receipt(bound, recorded_at=99)),
        _qualify(bound, _receipt(bound, model=None), _receipt(bound, effort=None)),
    ]
    assert all(v.counts_in_reliability and not v.profile_attributed for v in uncredited)
    credited = _qualify(bound, provider, _receipt(bound))
    assert credited.profile_attributed and credited.model_attributed
    report = profile_report([*uncredited, credited])
    row = next(c for c in report.coverage if c.provider == bound.provider)
    assert row.returned == row.attempts == len(uncredited) + 1
    assert row.profile_attributed == 1


def test_model_only_comparison_is_labeled_apart_from_profile() -> None:
    cursor = _bound(effort="fast=true")
    claude = _bound("claude-cloud", PINS["claude-cloud"])
    variant = _qualify(cursor, _receipt(cursor))
    model = _qualify(claude, _receipt(claude))
    assert not model.profile_attributed
    assert profile_report([variant, model]).comparison == "model"
    synthetic = dataclasses.replace(model, profile_attributed=True)
    assert profile_report([variant, synthetic]).comparison == "profile"
    assert profile_report([variant, synthetic, model]).comparison == "model"


def test_cursor_agent_receipt_binds_observed_environment_and_agent(tmp_path: Path) -> None:
    bound = _bound()
    expected = environment_fingerprint("cursor-cloud", RECORDED_ENV_ID)
    matching = dataclasses.replace(bound, environment_fingerprint=expected)
    with CursorApiFake() as fake:
        agent = _cursor_runner(fake, tmp_path).launch(_lane(bound))
        req = urllib.request.Request(
            f"{fake.base_url}/v1/agents/{agent.agent_id}", headers={"Authorization": "Bearer test-cursor-key"}
        )
        with urllib.request.urlopen(req, timeout=2.0) as response:
            body = json.loads(response.read())

    assert cursor_receipt(body, "different-agent", 115) is None
    assert cursor_receipt({"id": agent.agent_id, "env": {"type": "cloud"}}, agent.agent_id, 115) is None
    receipt = cursor_receipt(body, agent.agent_id, 115)
    assert receipt is not None and receipt.model is receipt.effort is None
    assert receipt.environment_fingerprint == expected
    verdict = qualify_attempt(bound, agent.agent_id, 110, True, [receipt], now=120, max_age_seconds=10)
    assert [r.code for r in verdict.refusals] == ["environment_mismatch"]
    assert not verdict.platform_attributed

    verdict = qualify_attempt(matching, agent.agent_id, 110, True, [receipt], now=120, max_age_seconds=10)
    assert verdict.platform_attributed and not verdict.model_attributed


def test_claude_machine_receipt_needs_independent_model_evidence() -> None:
    bound = _bound("claude-cloud", PINS["claude-cloud"])
    info = AgentInfo(ENVIRONMENTS["claude-cloud"], "v1")
    receipt = claude_receipt(info, "attempt-1", 115)
    verdict = _qualify(bound, receipt)
    assert verdict.platform_attributed and not verdict.model_attributed
    assert _qualify(bound, receipt, _receipt(bound)).model_attributed
    assert claude_receipt(AgentInfo("unknown", "v1"), "attempt-1", 115) is None


def test_receipt_must_be_after_launch_even_within_age_limit() -> None:
    bound = _bound()
    verdict = qualify_attempt(
        bound, "attempt-1", 116, True, [_receipt(bound)], now=120, max_age_seconds=10
    )
    assert [r.code for r in verdict.refusals] == ["receipt_stale"]


def test_receipt_refusal_reasons_are_bounded() -> None:
    raw = "/home/alice/private-env-acct@example.com"
    cursor = cursor_receipt({"id": "attempt-1", "env": {"id": raw}}, "attempt-1", 115)
    claude = claude_receipt(AgentInfo(raw, "v1"), "attempt-1", 115)
    assert cursor is not None and claude is not None
    assert cursor.environment_fingerprint != claude.environment_fingerprint
    for receipt in (cursor, claude):
        assert receipt.environment_fingerprint == environment_fingerprint(receipt.provider, raw)
        assert len(receipt.environment_fingerprint) == 16
        assert "alice" not in repr(receipt)

    bound = _bound()
    verdicts = [
        _qualify(bound),
        _qualify(bound, cursor),
        _qualify(bound, _receipt(bound, provider=raw)),
        _qualify(bound, _receipt(bound, attempt_id=raw)),
        _qualify(bound, _receipt(bound, recorded_at=0)),
        _qualify(bound, _receipt(bound, source=raw)),
        _qualify(bound, _receipt(bound, model=raw, effort=raw)),
        _qualify(bound, _receipt(bound, environment_fingerprint=raw)),
        _qualify(bound, {"payload": raw}),
    ]
    refusals = [r for verdict in verdicts for r in verdict.refusals]
    assert {r.code for r in refusals} == RECEIPT_REFUSAL_CODES
    rendered = json.dumps([dataclasses.asdict(v) for v in verdicts]) + repr(verdicts)
    for leaked in ("/home", "alice", "private-env", "example.com", "payload"):
        assert leaked not in rendered
    for refusal in refusals:
        assert refusal.provider == "cursor-cloud"
        assert refusal.field in {
            "receipts", "attempt_id", "provider", "source", "environment_fingerprint", "recorded_at", "model", "effort"
        }
        assert refusal.reason.startswith(f"{refusal.provider}: {refusal.field} ")


def _launch_both(
    fake: CursorApiFake, work_root: Path, cursor: BoundProfile, claude: BoundProfile, cursor_env: str | None = None
) -> str:
    agent = _cursor_runner(fake, work_root).launch(_lane(cursor, cursor_env))
    launch = _agent_launches(fake)[-1]
    runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=None, work_root=work_root), environ={})
    argv = runner.build_launch_argv(_lane(claude), cli_environment=ENVIRONMENTS["claude-cloud"])
    assert launch.json_body.get("model") == ({"id": cursor.model} if cursor.model else None)
    assert ("--model" in argv) is (claude.model is not None)
    return agent.agent_id


def _fake_env_bound(model: str | None) -> BoundProfile:
    request = ProfileRequest("cursor-cloud", model, None, environment_fingerprint("cursor-cloud", RECORDED_ENV_ID))
    profile = bind_profile(request, _capabilities("cursor-cloud"), READY).profile
    assert profile is not None
    return profile


def _report(*outcomes: object) -> ProfileReport:
    return profile_report(list(outcomes))


def _counts(report: ProfileReport) -> dict[str, tuple[int, ...]]:
    return {c.provider: dataclasses.astuple(c)[1:] for c in report.coverage}


def test_offline_pinned_pair_reports_a_model_comparison(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        cursor = bind_profile(_request("cursor-cloud", PINS["cursor-cloud"]), _cursor_advertised(fake), READY).profile
        claude = _bound("claude-cloud", PINS["claude-cloud"])
        assert cursor is not None
        agent_id = _launch_both(fake, tmp_path, cursor, claude)

    cursor_verdict = qualify_attempt(
        cursor, agent_id, 100, True, [_receipt(cursor, attempt_id=agent_id)], now=120, max_age_seconds=10
    )
    report = _report(cursor_verdict, _qualify(claude, _receipt(claude)))

    assert report.comparison == "model"
    assert report.refusals == ()
    assert _counts(report) == {"claude-cloud": (0, 1, 1, 1, 1, 0), "cursor-cloud": (0, 1, 1, 1, 1, 0)}


def test_platform_comparison_without_model_comparison(tmp_path: Path) -> None:
    cursor = _fake_env_bound(PINS["cursor-cloud"])
    claude = _bound("claude-cloud", None)
    with CursorApiFake() as fake:
        agent_id = _launch_both(fake, tmp_path, cursor, claude, RECORDED_ENV_ID)
        url = f"{fake.base_url}/v1/agents/{agent_id}"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer test-cursor-key"})
        with urllib.request.urlopen(req, timeout=2.0) as response:
            body = json.loads(response.read())

    cursor_verdict = qualify_attempt(
        cursor, agent_id, 100, True, [cursor_receipt(body, agent_id, 115)], now=120, max_age_seconds=10
    )
    claude_verdict = _qualify(claude, claude_receipt(AgentInfo(ENVIRONMENTS["claude-cloud"], "v1"), "attempt-1", 115))
    report = _report(cursor_verdict, claude_verdict)

    assert report.comparison == "platform"
    assert report.refusals == ()
    assert _counts(report) == {"claude-cloud": (0, 1, 1, 1, 0, 0), "cursor-cloud": (0, 1, 1, 1, 0, 0)}


def _binding_refusals(fake: CursorApiFake) -> dict[str, ProfileBinding]:
    capabilities = _cursor_advertised(fake)
    outside_trial = dataclasses.replace(_request("cursor-cloud", None), provider="gemini-cloud")
    return {
        "invalid_provider": bind_profile(outside_trial, capabilities, READY),
        "readiness_not_capable": bind_profile(_request("cursor-cloud", None), capabilities, PairReadinessReport()),
        "unsupported_model": bind_profile(_request("cursor-cloud", "gpt-9-unreleased"), capabilities, READY),
        "unsupported_effort": bind_profile(_request("cursor-cloud", "composer-2", "high"), capabilities, READY),
        "unknown_effort": bind_profile(_request("cursor-cloud", "auto", "fast=true"), capabilities, READY),
        "invalid_field": bind_profile(_request("cursor-cloud", None), None, READY),
    }


RECEIPT_EVIDENCE = {
    "receipt_missing": lambda cursor, agent_id: (),
    "receipt_swapped": lambda cursor, agent_id: (_receipt(cursor, attempt_id="attempt-2"),),
    "receipt_stale": lambda cursor, agent_id: (_receipt(cursor, attempt_id=agent_id, recorded_at=99),),
    "receipt_contradictory": lambda cursor, agent_id: (
        _receipt(cursor, attempt_id=agent_id, model="gemini-2.5-pro"),
    ),
    "environment_mismatch": lambda cursor, agent_id: (
        _receipt(cursor, attempt_id=agent_id, environment_fingerprint=_fingerprint("claude-cloud")),
    ),
}


def test_each_refusal_is_reported_and_blocks_any_comparison(tmp_path: Path) -> None:
    claude = _bound("claude-cloud", PINS["claude-cloud"])
    claude_ok = _qualify(claude, _receipt(claude))
    cursor = _fake_env_bound(PINS["cursor-cloud"])
    with CursorApiFake() as fake:
        outcomes: dict[str, object] = dict(_binding_refusals(fake))
        assert _agent_launches(fake) == []
        for code, evidence in RECEIPT_EVIDENCE.items():
            agent_id = _launch_both(fake, tmp_path / code, cursor, claude, RECORDED_ENV_ID)
            outcomes[code] = qualify_attempt(
                cursor, agent_id, 100, True, evidence(cursor, agent_id), now=120, max_age_seconds=10
            )
        launched_ids = [req.json_body["model"] for req in _agent_launches(fake)]
        assert launched_ids == [{"id": PINS["cursor-cloud"]}] * len(RECEIPT_EVIDENCE)

    assert set(outcomes) == BINDING_REFUSAL_CODES | RECEIPT_REFUSAL_CODES
    for code, outcome in outcomes.items():
        report = _report(outcome, claude_ok)
        assert report.comparison == "none", code
        assert code in {r.code for r in report.refusals}, code
        cursor_counts = _counts(report)["cursor-cloud"]
        if isinstance(outcome, ProfileBinding):
            assert cursor_counts[:2] == ((0, 0) if code == "invalid_provider" else (1, 0)), code
        else:
            assert cursor_counts == (0, 1, 1, 0, 0, 0), code


def test_launched_attempt_with_matching_evidence_still_compares(tmp_path: Path) -> None:
    claude = _bound("claude-cloud", PINS["claude-cloud"])
    cursor = _fake_env_bound(PINS["cursor-cloud"])
    with CursorApiFake() as fake:
        agent_id = _launch_both(fake, tmp_path, cursor, claude, RECORDED_ENV_ID)
    verdict = qualify_attempt(
        cursor, agent_id, 100, True, [_receipt(cursor, attempt_id=agent_id)], now=120, max_age_seconds=10
    )
    assert _report(verdict, _qualify(claude, _receipt(claude))).comparison == "model"


@pytest.mark.parametrize(
    "outcomes",
    [
        [],
        "verdicts",
        None,
        [object()],
        [ProfileBinding(None)],
    ],
)
def test_missing_or_malformed_outcomes_report_no_comparison(outcomes: object) -> None:
    claude = _bound("claude-cloud", PINS["claude-cloud"])
    verdicts = outcomes if not isinstance(outcomes, list) else [*outcomes, _qualify(claude, _receipt(claude))]
    report = profile_report(verdicts)
    assert report.comparison == "none"
    assert _counts(report)["cursor-cloud"] == (0, 0, 0, 0, 0, 0)


def test_an_unreadable_outcome_blocks_an_otherwise_attributed_pair() -> None:
    claude = _bound("claude-cloud", PINS["claude-cloud"])
    cursor = _bound("cursor-cloud", PINS["cursor-cloud"])
    pair = [_qualify(claude, _receipt(claude)), _qualify(cursor, _receipt(cursor))]
    assert profile_report(pair).comparison == "model"

    report = profile_report([*pair, ProfileVerdict("gemini-cloud", True, True, True, ())])

    assert report.comparison == "none"
    assert [(r.code, r.field, r.provider) for r in report.refusals] == [
        ("invalid_field", "verdicts", "unknown_provider")
    ]


def test_a_bound_profile_never_counts_as_an_attempt() -> None:
    report = _report(bind_profile(_request("cursor-cloud", None), _capabilities("cursor-cloud"), READY))
    assert report.comparison == "none"
    assert [(r.code, r.field) for r in report.refusals] == [("invalid_field", "verdicts")]


def test_one_unattributed_attempt_blocks_the_comparison() -> None:
    claude = _bound("claude-cloud", PINS["claude-cloud"])
    cursor = _bound("cursor-cloud", PINS["cursor-cloud"])
    claude_ok = _qualify(claude, _receipt(claude))
    report = _report(_qualify(cursor, _receipt(cursor)), _qualify(cursor, returned=False), claude_ok)
    assert report.comparison == "none"
    assert _counts(report)["cursor-cloud"] == (0, 2, 1, 1, 1, 0)


def test_report_never_leaks_payloads_or_locators() -> None:
    raw = "/home/alice/sk-ant-api03-SECRET acct_12345@example.com https://api.cursor.com/v1/agents/bc-77"
    cursor = _bound("cursor-cloud", PINS["cursor-cloud"])
    variant = _bound(effort="fast=true")
    forged_refusal = ReadinessRefusal(code=raw, field=raw, provider=raw, reason=raw)
    outcomes = [
        _qualify(variant, _receipt(variant)),
        bind_profile(_request("cursor-cloud", "auto", raw), _capabilities("cursor-cloud"), READY),
        bind_profile(_request("cursor-cloud", raw), _capabilities("cursor-cloud"), READY),
        bind_profile(ProfileRequest(raw, raw, raw, raw), {"items": [{"id": raw}]}, READY),
        _qualify(cursor, _receipt(cursor, model=raw, effort=raw, environment_fingerprint=raw)),
        _qualify(cursor, cursor_receipt({"id": "attempt-1", "env": {"id": raw}}, "attempt-1", 115)),
        ProfileVerdict("cursor-cloud", True, True, True, (forged_refusal,)),
        ProfileBinding(None, (forged_refusal,)),
        ProfileVerdict(raw, True, True, True, ()),
        {"payload": raw},
    ]

    report = profile_report(outcomes)

    rendered = json.dumps(dataclasses.asdict(report)) + repr(report)
    for leaked in (
        "/home", "alice", "sk-ant", "SECRET", "acct_", "example.com", "https", "bc-77",
        "payload", "composer-2", "fast", variant.environment_fingerprint,
    ):
        assert leaked not in rendered
    assert report.comparison == "none"
    assert all(isinstance(c, ProviderCoverage) for c in report.coverage)
    for refusal in report.refusals:
        assert refusal.code in BINDING_REFUSAL_CODES | RECEIPT_REFUSAL_CODES
        assert refusal.provider in (*TRIAL_PROVIDERS, "unknown_provider")
        assert refusal.reason.startswith(f"{refusal.provider}: {refusal.field} ")
