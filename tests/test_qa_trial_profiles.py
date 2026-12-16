from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import urllib.request

import pytest

from lib.qa_runners import Lane
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import DEFAULT_KEY_ENV, CursorCloudConfig, CursorCloudRunner
from lib.qa_trial_limits import TRIAL_PROVIDERS
from lib.qa_trial_profiles import (
    BINDING_REFUSAL_CODES,
    AdvertisedModel,
    BoundProfile,
    Capabilities,
    ProfileRequest,
    bind_profile,
    claude_capabilities,
    cursor_capabilities,
    environment_fingerprint,
    lane_for,
)
from lib.qa_trial_readiness import PairReadinessReport
from tests.cursor_api_fake import CursorApiFake



def _cursor_model(model_id: str, *params: dict[str, str]) -> dict[str, object]:
    variants = [{"params": [], "displayName": model_id, "isDefault": True}]
    variants += [{"params": [param], "displayName": f"{model_id} {param['value']}"} for param in params]
    return {"id": model_id, "displayName": model_id, "variants": variants}


CURSOR_MODELS_REPLY = {
    "items": [
        _cursor_model("claude-4-sonnet-thinking"),
        _cursor_model("o3", {"id": "reasoning", "value": "high"}),
        _cursor_model("gemini-2.5-pro"),
        _cursor_model("auto"),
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


def _lane(bound: BoundProfile | None) -> Lane:
    return lane_for(
        bound,
        lane_id="lane-1",
        brief="Run the journey.",
        repo="acme/app",
        base_ref="main",
        environment_name=ENVIRONMENTS["cursor-cloud" if bound is None else bound.provider],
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


def test_cursor_variant_params_the_runner_cannot_send_are_refused() -> None:
    binding = bind_profile(_request("cursor-cloud", "o3", "high"), _capabilities("cursor-cloud"), READY)

    assert binding.profile is None
    assert [(r.code, r.field) for r in binding.refusals] == [("unsupported_effort", "effort")]


def test_cursor_alias_binds_only_when_advertised() -> None:
    capabilities = cursor_capabilities({"items": [_cursor_model("o3")]})

    binding = bind_profile(_request("cursor-cloud", "auto"), capabilities, READY)

    assert binding.profile is None
    assert [r.code for r in binding.refusals] == ["unsupported_model"]


def test_advertised_effort_binds_as_pin_but_no_runner_can_launch_it() -> None:
    capabilities = Capabilities("claude-cloud", (AdvertisedModel("claude-sonnet-4-20250514", ("high",)),), frozenset())

    profile = bind_profile(_request("claude-cloud", "claude-sonnet-4-20250514", "high"), capabilities, READY).profile

    assert profile is not None
    assert (profile.model_kind, profile.effort, profile.effort_kind) == ("pin", "high", "pin")
    with pytest.raises(ValueError):
        _lane(profile)


@pytest.mark.parametrize("provider", TRIAL_PROVIDERS)
@pytest.mark.parametrize(
    ("model", "effort", "code", "field"),
    [
        ("gpt-9-unreleased", None, "unsupported_model", "model"),
        ("pin", "high", "unsupported_effort", "effort"),
        ("alias", "high", "unsupported_effort", "effort"),
        (None, "low", "unsupported_effort", "effort"),
    ],
)
def test_unsupported_variant_refuses_before_launch(
    provider: str, model: str | None, effort: str | None, code: str, field: str, tmp_path: Path
) -> None:
    model = {"pin": PINS[provider], "alias": ALIASES[provider]}.get(model, model)
    with CursorApiFake() as fake:
        capabilities = _cursor_advertised(fake) if provider == "cursor-cloud" else _capabilities(provider)

        binding = bind_profile(_request(provider, model, effort), capabilities, READY)

        assert binding.profile is None
        assert [(r.code, r.field, r.provider) for r in binding.refusals] == [(code, field, provider)]
        with pytest.raises(TypeError):
            _cursor_runner(fake, tmp_path).launch(_lane(binding.profile))
        assert _agent_launches(fake) == []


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
        {"models": ["o3"]},
        {"data": [{"id": "o3"}]},
    ],
)
def test_malformed_cursor_reply_advertises_nothing(reply: object) -> None:
    capabilities = cursor_capabilities(reply)

    binding = bind_profile(_request("cursor-cloud", None), capabilities, READY)

    assert capabilities is None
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
        bind_profile(_request("cursor-cloud", "o3", "/home/alice/effort"), cursor_capabilities(hostile_payload), None),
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
