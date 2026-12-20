from __future__ import annotations

import ast
import copy
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from lib.qa_runners import Lane, registered
from lib.qa_runners.grok_cli_plan import (
    LaunchPlan,
    LaunchTarget,
    PinRequest,
    Refusal,
    _unique,
    parse_proof_json,
    plan,
)
from lib.qa_trial_profiles import ALIAS, PIN, PROVIDER_DEFAULT, environment_fingerprint

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "lib/qa_runners/grok_cli_plan.py"

NOW = 1_800_000_000
ACCOUNT = "personal-acct-7238"


class _Absent:
    def __repr__(self) -> str:
        return "absent"


ABSENT = _Absent()


@pytest.fixture(autouse=True)
def _forbid_process_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("grok_cli_plan must not start a process")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)
    for name in ("execvp", "execvpe", "execv", "execve", "execl", "execlp", "execle", "execlpe"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _boom)


def _target(
    *,
    account: str = ACCOUNT,
    approved: frozenset[str] = frozenset({"grok-4.7"}),
    cli_params: frozenset[str] = frozenset({"effort", "speed"}),
) -> LaunchTarget:
    return LaunchTarget(
        lane_id="lane-7238",
        brief="Verify personal subscription QA launch plan",
        repo="maxharris1/factory",
        base_ref="main",
        account=account,
        environment_name="factory-qa",
        approved=approved,
        cli_params=cli_params,
    )


def _row(
    model: str = "grok-4.7",
    *,
    kind: str = PIN,
    available: bool = True,
    included: bool = True,
    efforts: list[str] | None = None,
    speeds: list[str] | None = None,
) -> dict[str, object]:
    return {
        "model": model,
        "kind": kind,
        "available": available,
        "included": included,
        "efforts": ["low", "medium", "high", "xhigh"] if efforts is None else efforts,
        "speeds": ["standard", "fast"] if speeds is None else speeds,
    }


def _proof(*, listing: list[dict[str, object]] | None = None, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "account": ACCOUNT,
        "observed_at": NOW - 60,
        "personal": True,
        "cloud_eligible": True,
        "substitution_blocked": True,
        "paid_credits_blocked": True,
        "topups_blocked": True,
        "overages_blocked": True,
        "listing": [_row()] if listing is None else listing,
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("request_obj", "listing", "approved", "cli_params", "expected"),
    [
        pytest.param(
            PinRequest("grok-4.7", "high", "fast"),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("plan", "grok-4.7", (("effort", "high"), ("speed", "fast"))),
            id="accept-pin-effort-and-speed",
        ),
        pytest.param(
            PinRequest("grok-4.7", "high", None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("plan", "grok-4.7", (("effort", "high"),)),
            id="accept-pin-effort-only",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, "fast"),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"speed"}),
            ("plan", "grok-4.7", (("speed", "fast"),)),
            id="accept-pin-speed-only",
        ),
        pytest.param(
            PinRequest(None, None, None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "missing-pin", "model"),
            id="refuse-none-pin",
        ),
        pytest.param(
            PinRequest("", None, None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "missing-pin", "model"),
            id="refuse-empty-pin",
        ),
        pytest.param(
            PinRequest("auto", None, None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7", "auto"}),
            frozenset({"effort", "speed"}),
            ("refusal", "auto", "model"),
            id="refuse-auto",
        ),
        pytest.param(
            PinRequest("Auto", None, None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7", "Auto"}),
            frozenset({"effort", "speed"}),
            ("refusal", "auto", "model"),
            id="refuse-capital-Auto",
        ),
        pytest.param(
            PinRequest("grok-auto", None, None),
            [_row("grok-auto")],
            frozenset({"grok-auto"}),
            frozenset({"effort", "speed"}),
            ("refusal", "auto", "model"),
            id="refuse-grok-auto",
        ),
        pytest.param(
            PinRequest("grok-default", None, None),
            [_row("grok-default")],
            frozenset({"grok-default"}),
            frozenset({"effort", "speed"}),
            ("refusal", "auto", "model"),
            id="refuse-grok-default",
        ),
        pytest.param(
            PinRequest("grok-latest", None, None),
            [_row("grok-latest")],
            frozenset({"grok-latest"}),
            frozenset({"effort", "speed"}),
            ("refusal", "auto", "model"),
            id="refuse-grok-latest",
        ),
        pytest.param(
            PinRequest("gpt-5", None, None),
            [_row("gpt-5")],
            frozenset({"gpt-5"}),
            frozenset({"effort", "speed"}),
            ("refusal", "non-grok", "model"),
            id="refuse-non-grok-gpt",
        ),
        pytest.param(
            PinRequest("claude-opus-5-5", None, None),
            [_row("claude-opus-5-5")],
            frozenset({"claude-opus-5-5"}),
            frozenset({"effort", "speed"}),
            ("refusal", "non-grok", "model"),
            id="refuse-non-grok-claude",
        ),
        pytest.param(
            PinRequest("grok-9", None, None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7", "grok-9"}),
            frozenset({"effort", "speed"}),
            ("refusal", "unknown", "model"),
            id="refuse-approved-but-not-listed",
        ),
        pytest.param(
            PinRequest("grok-4.7-mini", None, None),
            [_row("grok-4.7"), _row("grok-4.7-mini")],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "unknown", "model"),
            id="refuse-listed-but-not-approved",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, None),
            [_row("grok-4.7", kind=ALIAS, included=False)],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "substituted", "model"),
            id="refuse-alias-substituted",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, None),
            [_row("grok-4.7", kind=PROVIDER_DEFAULT, included=False)],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "substituted", "model"),
            id="refuse-provider-default-substituted",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, None),
            [_row("grok-4.7", included=False)],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "not-included", "model"),
            id="refuse-not-included",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, None),
            [_row("grok-4.7", available=False)],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "not-included", "model"),
            id="refuse-not-available",
        ),
        pytest.param(
            PinRequest("grok-4.7", "max", None),
            [_row("grok-4.7", efforts=["low", "high"])],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "unrepresentable", "effort"),
            id="refuse-effort-not-in-listing",
        ),
        pytest.param(
            PinRequest("grok-4.7", "high", None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"speed"}),
            ("refusal", "unrepresentable", "effort"),
            id="refuse-effort-not-in-cli-params",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, "fast"),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"effort"}),
            ("refusal", "unrepresentable", "speed"),
            id="refuse-speed-not-in-cli-params",
        ),
        pytest.param(
            PinRequest("grok-4.7", None, "turbo"),
            [_row("grok-4.7", speeds=["standard", "fast"])],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "unrepresentable", "speed"),
            id="refuse-speed-not-in-listing",
        ),
        pytest.param(
            PinRequest("grok-4.7", "", None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7"}),
            frozenset({"effort", "speed"}),
            ("refusal", "unrepresentable", "effort"),
            id="refuse-empty-effort",
        ),
        pytest.param(
            PinRequest("grok:latest", None, None),
            [_row("grok-4.7")],
            frozenset({"grok-4.7", "grok:latest"}),
            frozenset({"effort", "speed"}),
            ("refusal", "auto", "model"),
            id="refuse-colon-latest",
        ),
    ],
)
def test_pin_table(
    request_obj: PinRequest,
    listing: list[dict[str, object]],
    approved: frozenset[str],
    cli_params: frozenset[str],
    expected: tuple[object, ...],
) -> None:
    target = _target(approved=approved, cli_params=cli_params)
    result = plan(request_obj, _proof(listing=listing), target, NOW)
    if expected[0] == "plan":
        _, model, params = expected
        assert isinstance(result, LaunchPlan)
        assert isinstance(result.lane, Lane)
        assert result.lane.model == model
        assert result.lane.model_params == params
        assert result.lane.lane_id == target.lane_id
        assert result.lane.repo == target.repo
        assert result.lane.base_ref == target.base_ref
        assert result.lane.environment_name == target.environment_name
        assert result.account == ACCOUNT
        assert result.observed_at == NOW - 60
        assert result.environment_fingerprint == environment_fingerprint("grok-cli", target.environment_name)
    else:
        _, code, field = expected
        assert isinstance(result, Refusal)
        assert not isinstance(result, LaunchPlan)
        assert result == Refusal(code, field)


def test_bare_pin_never_infers_xhigh() -> None:
    proof = _proof(listing=[_row("grok-4.7", efforts=["low", "high", "xhigh"])])
    target = _target(approved=frozenset({"grok-4.7"}), cli_params=frozenset({"effort", "speed"}))

    bare = plan(PinRequest("grok-4.7", None, None), proof, target, NOW)
    assert isinstance(bare, LaunchPlan)
    assert bare.lane.model == "grok-4.7"
    assert bare.lane.model_params == ()

    suffixed = plan(PinRequest("grok-4.7-xhigh", None, None), proof, target, NOW)
    assert isinstance(suffixed, Refusal)
    assert suffixed == Refusal("unknown", "model")


def test_explicit_xhigh_pin_must_be_approved_and_listed_itself() -> None:
    proof = _proof(listing=[_row("grok-4.7-xhigh", efforts=[])])
    target = _target(approved=frozenset({"grok-4.7-xhigh"}), cli_params=frozenset())

    result = plan(PinRequest("grok-4.7-xhigh", None, None), proof, target, NOW)
    assert isinstance(result, LaunchPlan)
    assert result.lane.model == "grok-4.7-xhigh"
    assert result.lane.model_params == ()


_PROTECTION_CASES = [
    pytest.param(field, bad_value, code, id=f"{field}-{label}")
    for field, code in (
        ("personal", "not-personal"),
        ("cloud_eligible", "cloud-ineligible"),
        ("substitution_blocked", "substitution-risk"),
        ("paid_credits_blocked", "spend-unprotected"),
        ("topups_blocked", "spend-unprotected"),
        ("overages_blocked", "spend-unprotected"),
    )
    for bad_value, label in (
        (ABSENT, "absent"),
        (False, "false"),
        ("true", "str-true"),
        (1, "int-1"),
    )
]


@pytest.mark.parametrize(("field", "bad_value", "expected_code"), _PROTECTION_CASES)
def test_spend_proof_negative_protections(field: str, bad_value: object, expected_code: str) -> None:
    proof = _proof()
    if bad_value is ABSENT:
        del proof[field]
    else:
        proof[field] = bad_value
    result = plan(PinRequest("grok-4.7", "high", "fast"), proof, _target(), NOW)
    assert isinstance(result, Refusal)
    assert not isinstance(result, LaunchPlan)
    assert result == Refusal(expected_code, field)


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    [
        pytest.param(lambda _p: None, "invalid-proof", id="absent-proof"),
        pytest.param(lambda _p: {}, "invalid-proof", id="empty-proof"),
        pytest.param(lambda p: {**p, "unexpected": True}, "invalid-proof", id="extra-key"),
        pytest.param(lambda p: {**p, "observed_at": NOW - 3601}, "stale", id="stale-proof"),
        pytest.param(lambda p: {**p, "observed_at": NOW + 1}, "stale", id="future-proof"),
        pytest.param(lambda p: {**p, "observed_at": str(NOW - 10)}, "stale", id="non-int-observed-at-str"),
        pytest.param(lambda p: {**p, "observed_at": float(NOW - 10)}, "stale", id="non-int-observed-at-float"),
        pytest.param(lambda p: {**p, "observed_at": True}, "stale", id="non-int-observed-at-bool"),
        pytest.param(lambda p: {**p, "account": "other-acct"}, "wrong-account", id="wrong-account"),
        pytest.param(
            lambda p: {**p, "listing": [_row("grok-4.7"), _row("grok-4.7", included=False)]},
            "contradictory",
            id="duplicate-listing-row",
        ),
        pytest.param(
            lambda p: {**p, "listing": [_row("grok-4.7", kind=ALIAS, included=True)]},
            "contradictory",
            id="included-on-alias-row",
        ),
        pytest.param(
            lambda p: {**p, "listing": [_row("grok-4.7", kind=PROVIDER_DEFAULT, included=True)]},
            "contradictory",
            id="included-on-provider-default-row",
        ),
        pytest.param(
            lambda p: {k: v for k, v in p.items() if k != "account"},
            "invalid-proof",
            id="missing-account",
        ),
        pytest.param(
            lambda p: {k: v for k, v in p.items() if k != "observed_at"},
            "invalid-proof",
            id="missing-observed-at",
        ),
        pytest.param(
            lambda p: {k: v for k, v in p.items() if k != "listing"},
            "invalid-proof",
            id="missing-listing",
        ),
        pytest.param(
            lambda p: {**p, "listing": [{**_row("grok-4.7"), "extra": 1}]},
            "invalid-proof",
            id="extra-listing-row-key",
        ),
        pytest.param(
            lambda p: {**p, "listing": [{**_row("grok-4.7"), "efforts": "high"}]},
            "invalid-proof",
            id="string-efforts-not-sequence",
        ),
    ],
)
def test_spend_proof_negative(mutate: object, expected_code: str) -> None:
    proof = mutate(copy.deepcopy(_proof()))
    result = plan(PinRequest("grok-4.7", "high", "fast"), proof, _target(), NOW)
    assert isinstance(result, Refusal)
    assert not isinstance(result, LaunchPlan)
    assert result.code == expected_code


def test_spend_proof_negative_duplicate_json_keys() -> None:
    raw = (
        '{"account":"personal-acct-7238","observed_at":1799999940,"personal":true,'
        '"cloud_eligible":true,"substitution_blocked":true,"paid_credits_blocked":false,'
        '"paid_credits_blocked":true,"topups_blocked":true,"overages_blocked":true,"listing":[]}'
    )
    with pytest.raises(ValueError):
        json.loads(raw, object_pairs_hook=_unique)
    parsed = parse_proof_json(raw)
    assert isinstance(parsed, Refusal)
    assert parsed == Refusal("contradictory", "proof")


def test_spend_proof_complete_passes() -> None:
    result = plan(PinRequest("grok-4.7", "high", "fast"), _proof(), _target(), NOW)
    assert isinstance(result, LaunchPlan)
    assert result.lane.model == "grok-4.7"
    assert result.lane.model_params == (("effort", "high"), ("speed", "fast"))

    at_boundary = plan(PinRequest("grok-4.7"), _proof(observed_at=NOW - 3600), _target(), NOW)
    assert isinstance(at_boundary, LaunchPlan)
    at_now = plan(PinRequest("grok-4.7"), _proof(observed_at=NOW), _target(), NOW)
    assert isinstance(at_now, LaunchPlan)


def test_spend_proof_gate_order() -> None:
    bad_account_and_stale = _proof(account="other-acct", observed_at=NOW - 5000)
    assert plan(PinRequest("auto"), bad_account_and_stale, _target(), NOW) == Refusal("wrong-account", "account")

    contradictory_and_auto = _proof(listing=[_row("grok-4.7", kind=ALIAS, included=True)])
    assert plan(PinRequest("auto"), contradictory_and_auto, _target(), NOW) == Refusal("contradictory", "listing")

    assert parse_proof_json("not json") == Refusal("invalid-proof", "proof")
    assert parse_proof_json("[]") == Refusal("invalid-proof", "proof")


def test_refusal_carries_no_values() -> None:
    secret_account = "sekret-acct-7238"
    result = plan(
        PinRequest("grok-4.7", None, None),
        _proof(account=secret_account),
        _target(account="expected-acct"),
        NOW,
    )
    assert isinstance(result, Refusal)
    assert result.code == "wrong-account"
    assert secret_account not in repr(result)
    assert secret_account not in str(result)

    secret_key = "sekret-extra-key-7238"
    extra_result = plan(
        PinRequest("grok-4.7", None, None),
        {**_proof(), secret_key: "sekret-val-7238"},
        _target(),
        NOW,
    )
    assert isinstance(extra_result, Refusal)
    assert extra_result.code == "invalid-proof"
    assert secret_key not in repr(extra_result)
    assert secret_key not in str(extra_result)
    assert "sekret-val-7238" not in repr(extra_result)
    assert "sekret-val-7238" not in str(extra_result)


def test_post_gate_hook_runs_after_proof_and_pin() -> None:
    called: list[str] = []

    def _refuse_checkout(launch_plan: LaunchPlan) -> Refusal:
        called.append(launch_plan.lane.model or "")
        return Refusal("checkout-unsafe", "checkout")

    refused = plan(
        PinRequest("grok-4.7", "high", None),
        _proof(),
        _target(),
        NOW,
        post_gates=(_refuse_checkout,),
    )
    assert refused == Refusal("checkout-unsafe", "checkout")
    assert called == ["grok-4.7"]

    called.clear()
    early = plan(
        PinRequest("grok-4.7", "high", None),
        _proof(paid_credits_blocked=False),
        _target(),
        NOW,
        post_gates=(_refuse_checkout,),
    )
    assert early == Refusal("spend-unprotected", "paid_credits_blocked")
    assert called == []


def test_module_is_pure_and_registers_no_runner() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "subprocess" not in imported
    assert "grok-cli" not in registered()


def test_parametrize_ids_are_xdist_deterministic() -> None:
    addr_pattern = re.compile(r"\bat 0x[0-9a-fA-F]+\b")
    assert not addr_pattern.search(repr(ABSENT))

    parametrized_tests = 0
    for obj in list(globals().values()):
        for mark in getattr(obj, "pytestmark", ()):
            if mark.name != "parametrize":
                continue
            parametrized_tests += 1
            argvalues = mark.args[1] if len(mark.args) > 1 else mark.kwargs.get("argvalues", ())
            explicit_ids = mark.kwargs.get("ids")
            for idx, item in enumerate(argvalues):
                if hasattr(item, "id") and item.id is not None:
                    assert isinstance(item.id, str)
                    assert not addr_pattern.search(item.id), f"non-deterministic id: {item.id}"
                elif explicit_ids is None:
                    raw_values = getattr(item, "values", (item,))
                    for val in raw_values:
                        assert not addr_pattern.search(repr(val)), (
                            f"non-deterministic param repr at index {idx}: {val!r}"
                        )
    assert parametrized_tests > 0
