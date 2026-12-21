from __future__ import annotations

import ast
import copy
import json
import os
import re
import shlex
import struct
import subprocess
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from lib.qa_runners import Lane, registered
from lib.qa_runners.grok_cli_plan import (
    CheckoutSpec,
    LaunchPlan,
    LaunchTarget,
    PinRequest,
    Refusal,
    _matches_repo,
    _unique,
    inspect_checkout,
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
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls = []
    popen = subprocess.Popen

    def git_only(args, **kwargs):
        assert args[0] == "git" and not kwargs.get("shell") and not kwargs.get("executable")
        assert kwargs["env"]["PATH"] == "/usr/bin:/bin"
        if args[1] != "-C":
            calls.append(args)
            assert "push" not in args
            assert "safe.directory" not in " ".join(args)
            assert kwargs["stdin"] == subprocess.DEVNULL
            assert kwargs["env"]["GIT_CEILING_DIRECTORIES"] == str(Path(kwargs["cwd"]).parent)
            assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
            for key, value in (
                ("GIT_CONFIG_NOSYSTEM", "1"),
                ("GIT_TERMINAL_PROMPT", "0"),
                ("GIT_OPTIONAL_LOCKS", "0"),
                ("GIT_NO_LAZY_FETCH", "1"),
            ):
                assert kwargs["env"][key] == value
        return popen(args, **kwargs)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("grok_cli_plan must not replace the current process")

    monkeypatch.setattr(subprocess, "Popen", git_only)
    for name in ("execvp", "execvpe", "execv", "execve", "execl", "execlp", "execle", "execlpe"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _boom)
    return calls


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def git_fixture(tmp_path: Path) -> CheckoutSpec:
    remote = tmp_path / "remote/maxharris1/factory.git"
    remote.mkdir(parents=True)
    _git(remote, "init", "--bare", "-b", "main")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", remote.as_uri(), str(checkout))
    (checkout / "file").write_text("base")
    _git(checkout, "add", "file")
    _git(checkout, "commit", "-m", "base")
    base = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "switch", "-c", "qa/disposable-1")
    (checkout / "file").write_text("head")
    _git(checkout, "commit", "-am", "head")
    _git(checkout, "push", "-u", "origin", "HEAD")
    return CheckoutSpec(checkout, base, _git(checkout, "rev-parse", "HEAD"), "factory-qa")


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
    request: pytest.FixtureRequest,
    git_calls: list[list[str]],
) -> None:
    target = _target(approved=approved, cli_params=cli_params)
    checkout = request.getfixturevalue("git_fixture") if expected[0] == "plan" else None
    result = plan(request_obj, _proof(listing=listing), target, NOW, checkout)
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
        assert not git_calls
        _, code, field = expected
        assert isinstance(result, Refusal)
        assert not isinstance(result, LaunchPlan)
        assert result == Refusal(code, field)


def test_bare_pin_never_infers_xhigh(git_fixture: CheckoutSpec) -> None:
    proof = _proof(listing=[_row("grok-4.7", efforts=["low", "high", "xhigh"])])
    target = _target(approved=frozenset({"grok-4.7"}), cli_params=frozenset({"effort", "speed"}))

    bare = plan(PinRequest("grok-4.7", None, None), proof, target, NOW, git_fixture)
    assert isinstance(bare, LaunchPlan)
    assert bare.lane.model == "grok-4.7"
    assert bare.lane.model_params == ()

    suffixed = plan(PinRequest("grok-4.7-xhigh", None, None), proof, target, NOW, git_fixture)
    assert isinstance(suffixed, Refusal)
    assert suffixed == Refusal("unknown", "model")


def test_explicit_xhigh_pin_must_be_approved_and_listed_itself(git_fixture: CheckoutSpec) -> None:
    proof = _proof(listing=[_row("grok-4.7-xhigh", efforts=[])])
    target = _target(approved=frozenset({"grok-4.7-xhigh"}), cli_params=frozenset())

    result = plan(PinRequest("grok-4.7-xhigh", None, None), proof, target, NOW, git_fixture)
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


def test_spend_proof_complete_passes(git_fixture: CheckoutSpec) -> None:
    result = plan(PinRequest("grok-4.7", "high", "fast"), _proof(), _target(), NOW, git_fixture)
    assert isinstance(result, LaunchPlan)
    assert result.lane.model == "grok-4.7"
    assert result.lane.model_params == (("effort", "high"), ("speed", "fast"))

    at_boundary = plan(PinRequest("grok-4.7"), _proof(observed_at=NOW - 3600), _target(), NOW, git_fixture)
    assert isinstance(at_boundary, LaunchPlan)
    at_now = plan(PinRequest("grok-4.7"), _proof(observed_at=NOW), _target(), NOW, git_fixture)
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


def test_missing_checkout_refuses_before_trust() -> None:
    calls = []
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, post_gates=(calls.append,))
    assert result == Refusal("missing-checkout", "checkout")
    assert calls == []


def test_git_timeout_refuses_before_trust(git_fixture: CheckoutSpec, monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(args, **kwargs):
        assert args[0] == "git" and kwargs["timeout"] == 10
        raise subprocess.TimeoutExpired(args, kwargs["timeout"], stderr=b"private")

    monkeypatch.setattr(subprocess, "run", timeout)
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, git_fixture, post_gates=(pytest.fail,))
    assert result == Refusal("checkout-unsafe", "checkout_dir")


def test_post_gate_hook_runs_after_proof_pin_and_checkout(git_fixture: CheckoutSpec) -> None:
    called: list[str] = []

    def _refuse_checkout(launch_plan: LaunchPlan) -> Refusal:
        called.append(launch_plan.lane.model or "")
        return Refusal("checkout-unsafe", "checkout")

    refused = plan(
        PinRequest("grok-4.7", "high", None),
        _proof(),
        _target(),
        NOW,
        git_fixture,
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
        git_fixture,
        post_gates=(_refuse_checkout,),
    )
    assert early == Refusal("spend-unprotected", "paid_credits_blocked")
    assert called == []


def test_no_trust_or_push_calls() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in {"push", "trust", "grok"}
            assert "safe.directory" not in node.value
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "subprocess.run":
            assert ast.literal_eval(node.args[0].elts[0]) == "git"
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


def test_pin_and_proof_refusals_spawn_no_process(tmp_path: Path, git_calls: list[list[str]]) -> None:
    pin = PinRequest("grok-4.7")
    target = _target()
    spec = CheckoutSpec(tmp_path, "1" * 40, "2" * 40, target.environment_name)
    missing_dir = replace(spec, checkout_dir=tmp_path / "missing")
    other_env = replace(spec, environment_name="private")
    cases = [
        (pin, _proof(), replace(target, repo="bad/repo/name"), spec, Refusal("invalid-target", "repo")),
        (pin, _proof(personal=False), target, spec, Refusal("not-personal", "personal")),
        (PinRequest("auto"), _proof(), target, spec, Refusal("auto", "model")),
        (pin, _proof(), target, None, Refusal("missing-checkout", "checkout")),
        (pin, _proof(), target, {}, Refusal("invalid-checkout", "checkout")),
        (pin, _proof(), target, replace(spec, head="HEAD"), Refusal("invalid-checkout", "head")),
        (pin, _proof(), target, replace(spec, trusted_base="A" * 40), Refusal("invalid-checkout", "trusted_base")),
        (pin, _proof(), target, replace(spec, checkout_dir=""), Refusal("checkout-missing", "checkout_dir")),
        (pin, _proof(), target, missing_dir, Refusal("checkout-missing", "checkout_dir")),
        (pin, _proof(), target, other_env, Refusal("environment-mismatch", "environment_name")),
    ]
    for model, proof, lane, checkout, refusal in cases:
        assert plan(model, proof, lane, NOW, checkout, post_gates=(pytest.fail,)) == refusal
    assert inspect_checkout(spec, target, "wrong") == Refusal("environment-mismatch", "environment_name")
    assert not git_calls


@pytest.mark.parametrize("url", [
    "https://github.com/maxharris1/factory.git",
    "ssh://git@github.com/maxharris1/factory",
    "git@github.com:maxharris1/factory.git",
    "file:///tmp/remote/maxharris1/factory.git",
    "/tmp/remote/maxharris1/factory",
])
def test_checkout_repo_urls(url: str) -> None:
    assert _matches_repo(url, _target().repo)


@pytest.mark.parametrize("url", [
    "http://github.com/maxharris1/factory.git",
    "https://user:password@github.com/maxharris1/factory",
    "https://github.com/extra/maxharris1/factory.git",
    "ssh://git@github.com/not-maxharris1/factory",
    "git@github.com:maxharris1/factory.git.git",
    "file:///tmp/not-maxharris1/factory.git",
    "file:///tmp/maxharris1/factory.git?query",
    "file:///tmp/maxharris1/factory.git#fragment",
    "file:///tmp/ space/maxharris1/factory.git",
    "relative/maxharris1/factory",
])
def test_checkout_rejects_wrong_origins(url: str) -> None:
    assert not _matches_repo(url, _target().repo)


def test_checkout_clean_published_passes(
    git_fixture: CheckoutSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(git_fixture.checkout_dir)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unrelated"))
    target = _target()
    result = plan(PinRequest("grok-4.7"), _proof(), target, NOW, replace(git_fixture, checkout_dir=str(alias)))
    assert isinstance(result, LaunchPlan)
    assert result.cwd == str(alias.resolve())
    assert result.branch == "qa/disposable-1"
    assert result.head == git_fixture.head
    assert result.trusted_base == git_fixture.trusted_base
    assert result.lane.commits == (result.head, result.trusted_base)
    assert result.environment_fingerprint == environment_fingerprint("grok-cli", target.environment_name)
    assert json.loads(json.dumps(asdict(result)))["cwd"] == result.cwd
    same = plan(PinRequest("grok-4.7"), _proof(), target, NOW, replace(git_fixture, trusted_base=result.head))
    assert isinstance(same, LaunchPlan)
    assert same.lane.commits == (result.head,)


def test_checkout_macos_filesystem_config(git_fixture: CheckoutSpec) -> None:
    repo = Path(git_fixture.checkout_dir)
    _git(repo, "config", "core.ignoreCase", "true")
    _git(repo, "config", "core.precomposeUnicode", "true")
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, git_fixture)
    assert isinstance(result, LaunchPlan)

    # A second file on case-sensitive disks, a tracked edit on case-insensitive ones.
    (repo / "FILE").write_text("dirty")
    calls = []
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, git_fixture, post_gates=(calls.append,))
    assert result == Refusal("checkout-dirty", "checkout_dir")
    assert not calls


def test_checkout_clean_linked_worktree_passes(git_fixture: CheckoutSpec, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    _git(Path(git_fixture.checkout_dir), "worktree", "add", "-b", "qa/linked", str(linked))
    _git(linked, "push", "-u", "origin", "HEAD")
    spec = replace(git_fixture, checkout_dir=linked)
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, spec)
    assert isinstance(result, LaunchPlan)
    assert result.branch == "qa/linked" and result.cwd == str(linked.resolve())


def test_checkout_refuses_gitlink_before_nested_filter(git_fixture: CheckoutSpec, tmp_path: Path) -> None:
    repo = Path(git_fixture.checkout_dir)
    nested = repo / "sub"
    _git(repo, "init", "sub")
    (nested / ".gitattributes").write_text("f filter=fixture\n")
    (nested / "f").write_text("fixture\n")
    _git(nested, "add", ".")
    _git(nested, "commit", "-m", "nested")
    _git(repo, "add", "sub")
    _git(repo, "commit", "-m", "gitlink")
    _git(repo, "push", "origin", "HEAD")
    spec = replace(git_fixture, head=_git(repo, "rev-parse", "HEAD"))
    filtered = tmp_path / "filtered"
    _git(nested, "config", "filter.fixture.clean", f"tee {shlex.quote(str(filtered))}")
    os.utime(nested / "f", (5, 5))

    calls = []
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, spec, post_gates=(calls.append,))
    assert not filtered.exists()
    assert result == Refusal("checkout-unsafe", "checkout_dir")
    assert not calls

    nested.rename(tmp_path / "removed")
    _git(repo, "update-index", "--force-remove", "sub")
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, spec, post_gates=(calls.append,))
    assert result == Refusal("checkout-dirty", "checkout_dir")
    assert not calls


@pytest.mark.parametrize("scope", ["local", "worktree", "include"])
def test_checkout_refuses_http_config_before_remote(
    scope: str, git_fixture: CheckoutSpec, tmp_path: Path, git_calls: list[list[str]]
) -> None:
    repo = Path(git_fixture.checkout_dir)
    config = ["--local"]
    if scope == "worktree":
        _git(repo, "config", "extensions.worktreeConfig", "true")
        config = ["--worktree"]
    elif scope == "include":
        included = tmp_path / "included"
        _git(repo, "config", "include.path", str(included))
        config = ["--file", str(included)]
    _git(repo, "config", *config, "http.cookieFile", str(tmp_path / "jar"))
    _git(repo, "config", *config, "http.saveCookies", "true")
    calls = []
    result = plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, git_fixture, post_gates=(calls.append,))
    assert not any("ls-remote" in args for args in git_calls)
    assert result == Refusal("checkout-unsafe", "checkout_dir")
    assert not calls


def _cache_unrelated_parent(repo: Path, base: str) -> None:
    orphan = _git(repo, "rev-parse", "HEAD^")
    commits = sorted(_git(repo, "rev-list", "--all").splitlines())
    _git(repo, "-c", "commitGraph.generationVersion=1", "commit-graph", "write", "--reachable")
    path = repo / ".git/objects/info/commit-graph"
    graph = bytearray(path.read_bytes())
    # SHA-1 CDAT records contain a 20-byte tree, two parents, then generation and time.
    (data_offset,) = struct.unpack_from(">Q", graph, graph.index(b"CDAT") + 4)
    record = data_offset + 36 * commits.index(orphan)
    struct.pack_into(">I", graph, record + 20, commits.index(base))
    struct.pack_into(">I", graph, record + 28, 2 << 2)  # child of the generation-one base
    path.chmod(0o600)
    path.write_bytes(graph)


@pytest.mark.parametrize(("case", "code", "field"), [
    ("wrong-repo", "wrong-repo", "repo"),
    ("suffix-trap", "wrong-repo", "repo"),
    ("multiple-origins", "wrong-repo", "repo"),
    ("rewritten-origin", "wrong-repo", "repo"),
    ("custom-uploadpack", "checkout-unsafe", "checkout_dir"),
    ("assume-unchanged", "checkout-unsafe", "checkout_dir"),
    ("skip-worktree", "checkout-unsafe", "checkout_dir"),
    ("tracked", "checkout-dirty", "checkout_dir"),
    ("staged", "checkout-dirty", "checkout_dir"),
    ("untracked", "checkout-dirty", "checkout_dir"),
    ("detached", "checkout-detached", "branch"),
    ("main", "checkout-non-disposable", "branch"),
    ("master", "checkout-non-disposable", "branch"),
    ("unknown", "checkout-non-disposable", "branch"),
    ("base-branch", "checkout-non-disposable", "branch"),
    ("remote-advanced", "checkout-stale", "head"),
    ("local-ahead", "checkout-stale", "head"),
    ("tracking-stale", "checkout-stale", "head"),
    ("tracking-missing", "checkout-stale", "head"),
    ("unpublished", "checkout-unpublished", "branch"),
    ("wrong-head", "checkout-mismatched", "head"),
    ("missing-head", "missing-commit", "head"),
    ("missing-base", "missing-commit", "trusted_base"),
    ("sibling-base", "checkout-base-mismatch", "trusted_base"),
    ("grafted-orphan", "checkout-base-mismatch", "trusted_base"),
    ("commit-graph-orphan", "checkout-base-mismatch", "trusted_base"),
    ("environment", "environment-mismatch", "environment_name"),
    ("non-repo", "checkout-unsafe", "checkout_dir"),
    ("nested", "checkout-unsafe", "checkout_dir"),
])
def test_checkout_refusals(case: str, code: str, field: str, git_fixture: CheckoutSpec, tmp_path: Path) -> None:
    spec = git_fixture
    repo = Path(spec.checkout_dir)
    target = _target()
    tracking = "refs/remotes/origin/qa/disposable-1"
    if case in {"wrong-repo", "suffix-trap"}:
        name = "other-org/other-repo" if case == "wrong-repo" else "not-maxharris1/factory"
        _git(repo, "remote", "set-url", "origin", f"file:///private/{name}.git")
    elif case == "multiple-origins":
        _git(repo, "remote", "set-url", "--add", "origin", _git(repo, "remote", "get-url", "origin"))
    elif case == "rewritten-origin":
        _git(repo, "config", "url.file:///private/other.git.insteadOf", _git(repo, "remote", "get-url", "origin"))
    elif case == "custom-uploadpack":
        _git(repo, "config", "remote.origin.uploadpack", "git-upload-pack")
    elif case in {"assume-unchanged", "skip-worktree"}:
        _git(repo, "update-index", "--" + case, "file")
        (repo / "file").write_text("private")
    elif case in {"tracked", "staged", "untracked"}:
        (repo / ("new" if case == "untracked" else "file")).write_text("private")
        if case == "staged":
            _git(repo, "add", "file")
    elif case == "detached":
        _git(repo, "switch", "--detach")
    elif case in {"main", "master", "unknown", "unpublished"}:
        _git(repo, "switch", "-C", case)
    elif case == "base-branch":
        target = replace(target, base_ref="qa/disposable-1")
    elif case == "remote-advanced":
        other = tmp_path / "publisher"
        _git(tmp_path, "clone", "-b", "qa/disposable-1", _git(repo, "remote", "get-url", "origin"), str(other))
        _git(other, "commit", "--allow-empty", "-m", "advance")
        _git(other, "push", "origin", "HEAD")
    elif case == "local-ahead":
        _git(repo, "commit", "--allow-empty", "-m", "ahead")
        spec = replace(spec, head=_git(repo, "rev-parse", "HEAD"))
    elif case == "tracking-stale":
        _git(repo, "update-ref", tracking, spec.trusted_base)
    elif case == "tracking-missing":
        _git(repo, "update-ref", "-d", tracking)
    elif case == "wrong-head":
        spec = replace(spec, head=spec.trusted_base)
    elif case == "missing-head":
        spec = replace(spec, head="a" * 40)
    elif case == "missing-base":
        spec = replace(spec, trusted_base="b" * 40)
    elif case == "sibling-base":
        sibling = _git(repo, "commit-tree", "HEAD^{tree}", "-p", spec.trusted_base, "-m", "sibling")
        spec = replace(spec, trusted_base=sibling)
    elif case in {"grafted-orphan", "commit-graph-orphan"}:
        _git(repo, "switch", "--orphan", "qa/orphan")
        _git(repo, "commit", "--allow-empty", "-m", "orphan")
        if case == "commit-graph-orphan":
            _git(repo, "commit", "--allow-empty", "-m", "orphan tip")
        _git(repo, "push", "-u", "origin", "HEAD")
        spec = replace(spec, head=_git(repo, "rev-parse", "HEAD"))
        if case == "grafted-orphan":
            (repo / ".git/info/grafts").write_text(f"{spec.head} {spec.trusted_base}\n")
        else:
            _cache_unrelated_parent(repo, spec.trusted_base)
    elif case == "environment":
        spec = replace(spec, environment_name="private")
    elif case in {"non-repo", "nested"}:
        directory = (repo if case == "nested" else tmp_path) / "private"
        directory.mkdir()
        spec = replace(spec, checkout_dir=directory)

    home = tmp_path / "grok_home"
    calls = []

    def trust(launch: LaunchPlan) -> None:
        calls.append(launch)
        home.mkdir()

    result = plan(PinRequest("grok-4.7"), _proof(), target, NOW, spec, post_gates=(trust,))
    assert isinstance(result, Refusal)
    assert result == Refusal(code, field)
    assert "private" not in repr(result) and str(tmp_path) not in repr(result)
    assert calls == [] and not home.exists()


def test_plan_never_pushes(git_fixture: CheckoutSpec, tmp_path: Path) -> None:
    remote = tmp_path / "remote/maxharris1/factory.git"
    repo = Path(git_fixture.checkout_dir)
    before = _git(remote, "for-each-ref")
    assert isinstance(plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, git_fixture), LaunchPlan)
    assert _git(remote, "for-each-ref") == before
    _git(repo, "commit", "--allow-empty", "-m", "unpublished")
    ahead = replace(git_fixture, head=_git(repo, "rev-parse", "HEAD"))
    assert plan(PinRequest("grok-4.7"), _proof(), _target(), NOW, ahead) == Refusal("checkout-stale", "head")
    assert _git(remote, "for-each-ref") == before
    assert not (repo / ".git/FETCH_HEAD").exists()
