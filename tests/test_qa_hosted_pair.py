import ast
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.request
from contextlib import suppress
from dataclasses import asdict, fields as dataclass_fields, replace
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import pytest

from lib import qa_fixture_db, qa_hosted_pair
from lib.qa_browser_evidence import sanitize_report
from lib.qa_capabilities import MEASURED, UNAVAILABLE
from lib.qa_hosted_pair import (
    NEON_INPUT_UNKNOWNS, HostedPairArms, LiveMeter, NeonRefusal, PairArm, PairRecord, assess_neon_pair,
    reconcile_pairs,
    _launch_prepared, _load_neon_evidence, claude_collector, cursor_collector, gemini_collector, launch_neon_pair,
    neon_profile, prepare_neon_pair, qualify_neon_attempt, teardown_refusals,
)
from lib.qa_runners import AccountTarget, LaunchError, gemini_trial
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner, claude_probe_job
from lib.qa_runners.cursor_cloud import OBSERVATION_PREFIX, CursorCloudRunner, cursor_probe_job
from lib.qa_runners.gemini_trial import (
    NEON_LOW, AttemptResult, GeminiTrialRunner, LocalProcessTransport, TrialWorkspace, build_invocation,
)
from lib.qa_trial_limits import (
    CLEAN_PAIR, MAX_ARM_TIMEOUT_SECONDS, NEON_PAIR, TRIAL_PROVIDERS, MeterObservation, PairBudgetApproval, PairOptIn,
    PairStopCapability, StopReason, TrialLedger, TrialPair, TrialTarget, safe_summary, validate_preflight,
)
from lib.qa_trial_profiles import ProfileRequest, bind_profile, claude_capabilities, cursor_capabilities
from lib.qa_trial_profiles import ALIAS, PIN, environment_fingerprint, lane_for
from lib.qa_trial_readiness import (
    DEFAULT_MAX_AGE_SECONDS, REQUIRED_BROWSER_SIGNALS, _PRIVATE_PATH, _UNGROUPED_HEX, blinded_arm_payload,
)
from lib.redact import redact
from lib.usage_readings import CURSOR_UNOFFICIAL, LIVE, SOURCES, Reading
from scripts import qa_dashboard_reset, qa_gemini_stop_check as stop_check
from scripts import qa_hosted_pair as hosted
from scripts import qa_trial_preflight as preflight
from scripts.qa_trial_preflight import (
    INPUT_UNKNOWNS, POLL_SECONDS, ArmDisposition, ArmObservation, PairLaunch, _canonical,
)
from scripts.qa_trial_preflight import _load_evidence
from tests.cursor_api_fake import RECORDED_ENV_ID, CursorApiFake
from tests.test_qa_gemini_trial import (
    _chmod_tree, _make_readonly_checkout, _wait_for, _write_browser, _write_stand_in_client,
)
from tests.test_qa_observations import _qa
from tests.test_qa_trial_limits import FakeLauncher, good_auth
from tests.test_qa_trial_preflight import AUDIT_WRAPPER, _snapshot, stop_after_return
from tests.test_qa_trial_preflight import env as trial_env, evidence as trial_evidence  # noqa: F401
from tests.test_qa_trial_preflight import sandbox as trial_sandbox  # noqa: F401
from tests.test_qa_trial_profiles import CLAUDE_MODELS_REPLY, CURSOR_MODELS_REPLY, PINS, _cursor_runner
from tests.test_qa_trial_readiness import AUTHORITY_FIELDS, CLAUDE, CURSOR, FIXTURE_NOW, PROVIDERS, check, live_receipt

MACHINE = "ccpool_trial"
COST = Decimal("1")
READY = check([live_receipt(p) for p in PROVIDERS], env={})
TARGET = TrialTarget(READY.revision, "e" * 64)
DONE = {"kind": "done"}
TERMINAL = dict.fromkeys(PROVIDERS, True)
CHANGES = ("profile", "file", "lanes", "symlink", "config", "revision", "fixture_digest", "environment", "manifest")
FRESH = Reading("five_hour", 0.5, None, 1000)
READERS = {CLAUDE: lambda: (FRESH, SOURCES["claude"]), CURSOR: lambda: (FRESH, LIVE)}


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("fault", [
    "missing", "raises", "wrong-source", CURSOR_UNOFFICIAL, None,
    *({"used": value} for value in (None, "0.5", True, float("nan"), float("inf"), -1, 1, 2)),
    *({"observed_at": value} for value in (699, 1301, True, "1000", float("nan"), float("inf"))),
    {"source_at": 699}, {"resets_at": 1000}, {"resets_at": float("nan")}, {"absent": 1},
])
def test_live_meter_unknown_reading_is_unavailable(tmp_path, provider, fault):
    def read():
        if fault == "raises":
            raise OSError
        if fault is None:
            return None
        if fault == "wrong-source":
            return FRESH, LIVE if provider == CLAUDE else SOURCES["claude"]
        if fault == CURSOR_UNOFFICIAL:
            return FRESH, CURSOR_UNOFFICIAL
        return replace(FRESH, **fault), READERS[provider]()[1]

    readers = READERS.copy()
    if fault == "missing":
        del readers[provider]
    else:
        readers[provider] = read
    meter = LiveMeter(readers, clock=lambda: 1000)
    observation = meter.observe()
    assert observation == MeterObservation(False, False)
    assert validate_preflight(good_auth(meter=observation)).reasons == ("meter-unavailable",)
    ledger, launcher = TrialLedger(tmp_path), FakeLauncher()
    decision = ledger.launch(good_auth(), launcher, provider=CLAUDE, worst_case_cost=COST, meter_probe=meter)
    assert not decision.allowed and decision.reasons == ("preflight-not-allowed",)
    assert not launcher.calls and ledger.snapshot().total_attempts == 0


def test_live_meter_rechecks_both_providers_at_each_reservation(tmp_path):
    assert LiveMeter(READERS, clock=lambda: 1000).observe() == MeterObservation(True, True)
    readings = iter([(FRESH, SOURCES["claude"]), (FRESH, LIVE)])
    meter = LiveMeter({**READERS, CLAUDE: lambda: next(readings)}, clock=lambda: 1300)
    ledger, launcher = TrialLedger(tmp_path), FakeLauncher()
    first, second = [
        ledger.launch(good_auth(), launcher, provider=p, worst_case_cost=COST, meter_probe=meter) for p in PROVIDERS
    ]
    assert first.allowed and not second.allowed and second.reasons == ("preflight-not-allowed",)
    assert launcher.calls == [(CLAUDE, COST)] and ledger.snapshot().total_attempts == 1


def _fake_cli(tmp_path):
    cli = SimpleNamespace(calls=[], launches=[], machine=MACHINE, code=0, stop_error=False, chunks=[], missing=False)

    def run(argv, **kwargs):
        cli.calls.append(argv)
        if cli.missing:
            raise FileNotFoundError(argv[0])
        if argv[1] == "init":
            Path(argv[-1]).mkdir()
        if "-p" in argv and cli.stop_error:
            return subprocess.CompletedProcess(argv, 1, "", "stop failed")
        return subprocess.CompletedProcess(argv, 0, TARGET.revision if argv[1] == "rev-parse" else "", "")

    def launch(argv, **kwargs):
        cli.launches.append(argv)
        output = dict(session_id="session_trial", url="https://claude.ai/code/session_trial", machine=cli.machine)
        return subprocess.CompletedProcess(argv, cli.code, json.dumps(output), "")

    def runner(work_root):
        config = ClaudeCloudConfig(tmp_path / "config", work_root, tmp_path / "cache")
        return ClaudeCloudRunner(config, run=run, run_pty=launch, home=tmp_path, environ={})

    cli.runner = runner
    return cli


def _claude_collector(qa, cli, lane):
    return claude_collector(claude_probe_job(qa, lane, "run", browser=True), qa, lambda agent: lambda: cli.chunks.pop(0))


@pytest.fixture
def local(tmp_path):
    qa = _qa()
    cli = _fake_cli(tmp_path)

    def arm(runner, caps, env, collector):
        provider = caps.provider
        request = ProfileRequest(provider, PINS[provider], None, environment_fingerprint(provider, env))
        bound = bind_profile(request, caps, READY).profile
        return PairArm(runner, request, caps, bound, env, runner.config.work_root, "lane", collector)

    claude = cli.runner(tmp_path / CLAUDE)
    with CursorApiFake() as api:
        cursor = _cursor_runner(api, tmp_path / CURSOR)
        arms = {
            CLAUDE: arm(claude, claude_capabilities(CLAUDE_MODELS_REPLY), MACHINE, _claude_collector(qa, cli, "lane")),
            CURSOR: arm(cursor, cursor_capabilities(CURSOR_MODELS_REPLY), RECORDED_ENV_ID,
                        cursor_collector(cursor_probe_job(qa, "lane", "run", browser=True), qa)),
        }
        pair = HostedPairArms(arms, target=TARGET, readiness=READY, repo="acme/app")
        yield SimpleNamespace(api=api, cli=cli, arms=arms, pair=pair, payload=blinded_arm_payload(live_receipt(CLAUDE)))


def test_arms_send_identical_payload_over_local_transports(local):
    pair = local.pair
    ids = {p: pair.launch(p, COST, local.payload) for p in PROVIDERS}
    [post] = local.api.requests
    [argv] = local.cli.launches
    assert (post.method, post.path) == ("POST", "/v1/agents")
    assert post.json_body["repos"][0]["startingRef"] == TARGET.revision
    assert post.json_body["model"]["id"] == PINS[CURSOR]
    assert argv[argv.index("--model") + 1] == PINS[CLAUDE]
    brief = post.json_body["prompt"]["text"]
    assert brief == argv[argv.index("--cloud") + 1]
    assert brief.split("\n", 1)[1] == _canonical(local.payload)
    local.cli.chunks.append(b"")
    for provider, agent in ids.items():
        assert pair.observe(provider, agent) == ArmObservation("running", 0, 0)
        assert not pair.confirm_stopped("r", provider, agent)
        pair.request_stop("r", provider, agent, StopReason.OPERATOR_CANCELLED)
        assert pair.confirm_stopped("r", provider, agent)
    assert local.api.cancel_statuses and any("-p" in argv for argv in local.cli.calls)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("fault", ["none", "receipt", "missing", "unavailable", "no-browser", "incomplete"])
def test_arm_receipt_mismatch_observes_bad_evidence(local, provider, fault, monkeypatch):
    if fault == "receipt":
        monkeypatch.setattr("tests.cursor_api_fake.RECORDED_ENV_ID", "another-environment")
        local.cli.machine = "another-machine"
    agent = local.pair.launch(provider, COST, local.payload)
    report = dict(expected=[], observed=[], instrumentation=dict.fromkeys(REQUIRED_BROWSER_SIGNALS, MEASURED))
    records = [] if fault == "no-browser" else [dict(kind="browser", **report)]
    if fault in ("missing", "unavailable"):
        other = {key: MEASURED for key in REQUIRED_BROWSER_SIGNALS if key != "console"}
        if fault == "unavailable":
            other["console"] = UNAVAILABLE
        records.append(dict(records[0], instrumentation=other))
    if fault != "incomplete":
        records.append(DONE)
    lines = [_canonical(record) for record in records]
    if provider == CURSOR:
        local.api.set_run_status(agent, "FINISHED")
        text = "\n".join(f"{OBSERVATION_PREFIX} {line}" for line in lines)
        local.api.set_conversation(agent, [dict(id="m1", type="assistant_message", text=text)])
    else:
        stream = "\n".join(lines).encode()
        local.cli.chunks.extend([stream[:6], b"", stream[6:], None])
        assert local.pair.observe(provider, agent) == ArmObservation("running", 0, 0)
    seen = local.pair.observe(provider, agent)
    if fault == "none":
        bundle = _canonical([sanitize_report(report)])
        assert seen == ArmObservation("returned", len(_canonical(DONE)), len(bundle.encode()))
    else:
        assert seen.state == "bad_evidence"
    assert local.pair.verdicts[provider].platform_attributed == (fault != "receipt")
    assert local.pair.browser_ok[provider] == (fault not in ("missing", "unavailable", "no-browser"))
    calls = (local.api.requests, list(local.cli.calls))
    assert local.pair.observe(provider, agent) == seen
    assert calls == (local.api.requests, local.cli.calls)
    assert local.pair.confirm_stopped("r", provider, agent)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_arm_launch_error_is_a_failed_start_without_retry(local, provider):
    local.api.fail_next("POST", "/v1/agents", 500)
    local.cli.code = 1
    with pytest.raises(LaunchError):
        local.pair.launch(provider, COST, local.payload)
    with pytest.raises(ValueError, match="arm-already-attempted"):
        local.pair.launch(provider, COST, local.payload)
    assert len(local.api.requests) == int(provider == CURSOR)
    assert len(local.cli.launches) == int(provider == CLAUDE)


@pytest.mark.parametrize("provider,change", [(p, c) for p in PROVIDERS for c in CHANGES] + [(CLAUDE, "pool")])
def test_arm_launch_rechecks_binding_before_request(local, provider, change, tmp_path):
    arm = local.arms[provider]
    root = arm.work_root
    if change == "profile":
        object.__setattr__(arm.capabilities, "models", ())
    elif change == "file":
        root.mkdir()
        (root / "old").touch()
    elif change == "lanes":
        (root / "lanes").mkdir(parents=True)
    elif change == "symlink":
        (tmp_path / "other").mkdir()
        root.symlink_to(tmp_path / "other")
    elif change == "config":
        arm.runner.config = replace(arm.runner.config, work_root=tmp_path / "other")
    elif change == "pool":
        pool = (AccountTarget("a", "ccpool_a"), AccountTarget("b", "ccpool_b"))
        arm.runner.config = replace(arm.runner.config, environments={MACHINE: pool})
    elif change in ("revision", "fixture_digest"):
        local.payload[change] = "a" + local.payload[change][1:]
    elif change == "manifest":
        local.pair._target = replace(TARGET, manifest_digest="a" * 64)
    else:
        object.__setattr__(arm, "environment_name", "changed")
    with pytest.raises(ValueError, match="binding-mismatch:"):
        local.pair.launch(provider, COST, local.payload)
    assert not local.api.requests and not local.cli.calls and not local.cli.launches


def test_pair_requires_exactly_one_isolated_runner_per_provider(local):
    left, right = local.arms[CLAUDE], local.arms[CURSOR]
    for arms in ({CLAUDE: left}, {**local.arms, "extra": right}, {CLAUDE: right, CURSOR: left},
                 {CLAUDE: left, CURSOR: replace(right, work_root=left.work_root / "nested")}):
        with pytest.raises(ValueError):
            HostedPairArms(arms, target=TARGET, readiness=READY, repo="acme/app")


def test_changed_payload_cannot_reach_second_runner(local):
    local.pair.launch(CLAUDE, COST, local.payload)
    local.payload["boot"] = ["changed"]
    with pytest.raises(ValueError, match="binding-mismatch:payload"):
        local.pair.launch(CURSOR, COST, local.payload)
    assert not local.api.requests


def test_claude_cannot_return_before_confirmed_stop(local):
    agent = local.pair.launch(CLAUDE, COST, local.payload)
    local.cli.stop_error = True
    signals = dict.fromkeys(REQUIRED_BROWSER_SIGNALS, MEASURED)
    report = dict(kind="browser", expected=[], observed=[], instrumentation=signals)
    local.cli.chunks.extend([f"{_canonical(report)}\n{_canonical(DONE)}".encode(), None])
    with pytest.raises(LaunchError, match="stop"):
        local.pair.observe(CLAUDE, agent)
    assert not local.pair.confirm_stopped("r", CLAUDE, agent)


def test_pair_record_render_is_redacted_and_authority_free(local, tmp_path):
    ledger = TrialLedger(tmp_path / "ledger")
    launcher = SimpleNamespace(launch=lambda p, cost: local.pair.launch(p, cost, local.payload))
    ids = {p: ledger.launch(good_auth(), launcher, provider=p, worst_case_cost=COST).arm_id for p in PROVIDERS}
    signals = dict.fromkeys(REQUIRED_BROWSER_SIGNALS, MEASURED)
    report = dict(kind="browser", expected=[], observed=[], instrumentation=signals)
    local.cli.chunks.extend([f"{_canonical(report)}\n{_canonical(DONE)}".encode(), None])
    local.api.set_run_status(ids[CURSOR], "FINISHED")
    text = f"{OBSERVATION_PREFIX} {_canonical(DONE)}"
    local.api.set_conversation(ids[CURSOR], [dict(id="m1", type="assistant_message", text=text)])
    assert local.pair.observe(CLAUDE, ids[CLAUDE]).state == "returned"
    assert local.pair.observe(CURSOR, ids[CURSOR]).state == "bad_evidence"
    ledger.request_stop(StopReason.OPERATOR_CANCELLED, stopper=local.pair)
    dispositions = {
        CLAUDE: ArmDisposition("returned", stop_confirmed=False),
        CURSOR: ArmDisposition("bad_evidence", ("operator-cancelled",), stop_confirmed=False),
    }
    launch = PairLaunch(PROVIDERS, dispositions, ledger=safe_summary(ledger.snapshot()))
    digest = hashlib.sha256(_canonical(local.payload).encode()).hexdigest()
    record = PairRecord.of(launch, local.pair, payload_digest=digest, terminal=TERMINAL)
    out = record.render()
    data = json.loads(out)
    assert data["routing_authority"] == data["launch_authority"] == "none"
    assert redact(out) == out.replace('_authority":"none"', '_authority":[redacted]')
    assert not _PRIVATE_PATH.search(out) and not _UNGROUPED_HEX.search(out)
    assert all(agent not in out for agent in ids.values())
    assert data["assignment"] == {
        "order": list(PROVIDERS), "lane_ids": dict.fromkeys(PROVIDERS, "lane"),
        "payload_digest": bytes.fromhex(digest).hex(":", 8),
    }
    for provider in PROVIDERS:
        assert data["served_profile"][provider] == {
            "model": PINS[provider], "model_kind": "pin", "effort_kind": "omitted",
            "platform_attributed": True, "model_attributed": False, "profile_attributed": False,
        }
        assert data["stages"][provider] == ["reserved", "launched", dispositions[provider].outcome]
    assert data["browser_evidence"] == {CLAUDE: "verified", CURSOR: "unverified"}
    assert data["spend"] == {"reserved_worst_case": {CLAUDE: "1", CURSOR: "1", "total": "2"}, "measured": "unknown"}
    assert data["shutdown"] == {
        "stop_confirmed": dict.fromkeys(PROVIDERS, False), "terminal_confirmed": TERMINAL,
        "escalation_required": True, "unconfirmed_stop_count": 2,
    }
    assert data["reasons"][CURSOR] == ["operator-cancelled"]
    with pytest.raises(ValueError, match="init=False"):
        replace(record, routing_authority="allowed")

    path = ledger.dir / "pair-record.json"
    with pytest.raises(ValueError):
        PairRecord.of(launch, local.pair, payload_digest="ab", terminal=TERMINAL)
    for unsafe in ("/private/trial", "a" * 40, "https://example.org", "x" * 1024):
        dispositions[CURSOR] = ArmDisposition("bad_evidence", (unsafe,))
        bad = PairRecord.of(launch, local.pair, payload_digest=digest, terminal=TERMINAL)
        with pytest.raises(ValueError, match="unsafe pair record"):
            bad.render()
        with pytest.raises(ValueError, match="unsafe pair record"):
            bad.write(ledger)
        assert not path.exists()
    path.symlink_to(ledger.ledger_path)
    with pytest.raises(OSError):
        record.write(ledger)
    path.unlink()
    path.hardlink_to(ledger.ledger_path)
    with pytest.raises(OSError):
        record.write(ledger)
    assert ledger.snapshot().total_attempts == 2
    path.unlink()
    assert record.write(ledger) == path and path.read_text() == out
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_pair_record_failed_start_preserves_charge_without_attribution(local, tmp_path):
    ledger = TrialLedger(tmp_path / "ledger")
    local.cli.code = 1
    launcher = SimpleNamespace(launch=lambda p, cost: local.pair.launch(p, cost, local.payload))
    decision = ledger.launch(good_auth(), launcher, provider=CLAUDE, worst_case_cost=COST)
    dispositions = {
        CLAUDE: ArmDisposition("failed_start", decision.reasons),
        CURSOR: ArmDisposition("not_launched", ("pair-stopped",)),
    }
    launch = PairLaunch((CLAUDE,), dispositions, ledger=safe_summary(ledger.snapshot()))
    data = json.loads(PairRecord.of(launch, local.pair, payload_digest="a" * 64, terminal=TERMINAL).render())
    assert data["stages"] == {CLAUDE: ["reserved", "failed_start"], CURSOR: ["not_launched"]}
    assert data["served_profile"] == dict.fromkeys(PROVIDERS)
    assert data["browser_evidence"] == dict.fromkeys(PROVIDERS, "not_observed")
    assert data["spend"]["reserved_worst_case"] == {CLAUDE: "1", CURSOR: "0", "total": "1"}



def _arm(tmp_path, provider):
    reply = CLAUDE_MODELS_REPLY if provider == CLAUDE else CURSOR_MODELS_REPLY
    return {
        "model": PINS[provider], "effort": None, "environment": "factory-qa",
        "work_root": str(tmp_path / "arms" / provider), "lane_id": f"lane-{provider}", "capabilities": reply,
    }


def _drop(*path):
    def edit(case):
        *parents, leaf = path
        target = case
        for key in parents:
            target = target[key]
        del target[leaf]
    return edit


def _set(*path, value):
    def edit(case):
        *parents, leaf = path
        target = case
        for key in parents:
            target = target[key]
        target[leaf] = value
    return edit


def _edits(*changes):
    def edit(case):
        for change in changes:
            change(case)
    return edit


def _receipt_root_loop(case):
    loop = case["tmp"] / "loop"
    loop.symlink_to(loop)
    case["evidence"]["receipts"][CLAUDE]["paths"]["workspace_root"] = str(loop)


def _reader(provider, **fields):
    reading = replace(FRESH, **{"observed_at": FIXTURE_NOW, **fields})
    return lambda: (reading, READERS[provider]()[1])


def _local_transports(api, cli, readers, roots):
    qa = _qa()

    def build(pair, env):
        arms = pair["arms"]
        root = {p: roots.get(p, Path(arms[p]["work_root"])) for p in PROVIDERS}
        cursor_job = cursor_probe_job(qa, arms[CURSOR]["lane_id"], "run", browser=True)
        return hosted.Transports(
            runners={CLAUDE: cli.runner(root[CLAUDE]), CURSOR: _cursor_runner(api, root[CURSOR])},
            collectors={
                CLAUDE: _claude_collector(qa, cli, arms[CLAUDE]["lane_id"]), CURSOR: cursor_collector(cursor_job, qa),
            },
            meter_readers=readers,
        )

    return build


def _local(*edits):
    def edit(case):
        case["local"] = True
        case["transports"] = _local_transports(case["api"], case["cli"], case["readers"], case["roots"])
        for change in edits:
            change(case)
    return edit


def _raises(pair, env):
    raise RuntimeError("no transport")


def _seed_ledger(case):
    (case["tmp"] / "ledger").mkdir()
    (case["tmp"] / "ledger" / "trial-ledger.jsonl").write_text("{}\n")


def _work_root(provider, kind):
    def edit(case):
        tmp = case["tmp"]
        root = tmp / "arms" / provider
        if kind == "non-empty":
            root.mkdir(parents=True)
            (root / "old").touch()
        elif kind == "symlink":
            root.parent.mkdir()
            root.symlink_to(tmp / "elsewhere", target_is_directory=True)
        elif kind == "config":
            case["roots"][provider] = tmp / "other" / provider
        else:
            parent = {"ledger": tmp / "ledger", "receipt": tmp / provider / "workspace_root"}.get(kind, tmp / kind)
            case["pair"]["arms"][provider]["work_root"] = str(parent / "arm")
    return edit


def _dotdot_work_root(provider, kind):
    def edit(case):
        tmp = case["tmp"]
        target = {"production": tmp / "production", "receipt": tmp / provider / "workspace_root"}[kind] / "sub"
        target.mkdir(parents=True)
        (tmp / "hop").symlink_to(target, target_is_directory=True)
        case["pair"]["arms"][provider]["work_root"] = str(tmp / "hop" / ".." / f"arm_{provider}")
    return edit


def _mkdir(name):
    return lambda case: (case["tmp"] / name).mkdir()


def _dotdot_used_ledger(case):
    _seed_ledger(case)
    (case["tmp"] / "other" / "sub").mkdir(parents=True)
    (case["tmp"] / "sub").symlink_to(case["tmp"] / "other" / "sub", target_is_directory=True)
    case["ledger"] = "sub/../ledger"


def _case(tmp_path, evidence, api):
    pair = {"repo": "example/repo", "arms": {p: _arm(tmp_path, p) for p in PROVIDERS}}
    readers = {p: _reader(p) for p in PROVIDERS}
    return {
        "evidence": evidence, "pair": pair, "ledger": "ledger", "launch": True, "tmp": tmp_path, "local": False,
        "transports": None, "api": api, "cli": _fake_cli(tmp_path), "readers": readers, "roots": {},
    }


def _argv(case):
    tmp_path = case["tmp"]
    argv = ["--launch"] if case["launch"] else []
    for flag, name in (("--evidence", "evidence"), ("--pair", "pair")):
        if case[name] is not None:
            data = case[name] if isinstance(case[name], bytes) else json.dumps(case[name]).encode()
            (tmp_path / f"{name}.json").write_bytes(data)
            argv += [flag, str(tmp_path / f"{name}.json")]
    if case["ledger"] is not None:
        argv += ["--ledger-dir", str(tmp_path / case["ledger"]) + "/" * case["ledger"].endswith("/")]
    return argv


REFUSALS = [
    ("no-args", None, "pair"),
    ("no-launch", _set("launch", value=False), "launch-not-requested"),
    ("evidence-absent", _set("evidence", value=None), "evidence"),
    ("evidence-unreadable", _set("evidence", value=b"{"), "evidence-invalid:evidence"),
    ("evidence-nan", _set("evidence", "meter", "available", value=float("nan")), "evidence-invalid:evidence"),
    *((f"receipt:{p}", _drop("evidence", "receipts", p), f"receipt:{p}") for p in PROVIDERS),
    *((f"{name}-absent", _drop("evidence", name), name.replace("_", "-"))
      for name in ("target", "opt_in", "approval", "meter", "stop_capability")),
    ("opt-in-disabled", _set("evidence", "opt_in", "enabled", value=False), "opt-in-disabled"),
    ("approval-refused", _set("evidence", "approval", "approved", value=False), "approval-not-granted"),
    *((f"cap-{cap!r}:{p}", _set("evidence", "approval", "provider_caps", p, value=cap), f"provider-cap-invalid:{p}")
      for p in PROVIDERS for cap in (0, -1, "1", True)),
    ("cap-nan", _set("evidence", "approval", "provider_caps", CLAUDE, value=float("nan")), "evidence-invalid:evidence"),
    *((f"cap-missing:{p}", _drop("evidence", "approval", "provider_caps", p), "provider-caps-mismatch")
      for p in PROVIDERS),
    ("total-cap-missing", _drop("evidence", "approval", "total_cap"), "evidence-invalid:approval"),
    *((f"total-cap-{cap!r}", _set("evidence", "approval", "total_cap", value=cap), "total-cap-invalid")
      for cap in (0, -1, "2", True)),
    ("total-cap-exceeded", _set("evidence", "approval", "total_cap", value=1), "total-cap-exceeded"),
    ("meter-unavailable", _set("evidence", "meter", "available", value=False), "meter-unavailable"),
    ("meter-untrustworthy", _set("evidence", "meter", "trustworthy", value=False), "meter-untrustworthy"),
    *((f"stop-unconfirmed-{len(confirmed)}", _set("evidence", "stop_capability", "confirmed_providers",
                                                  value=confirmed), "stop-capability-unconfirmed")
      for confirmed in ([CLAUDE], [])),
    ("opt-in-revision", _set("evidence", "opt_in", "revision", value="e" * 40), "opt-in-target-mismatch"),
    ("approval-digest", _set("evidence", "approval", "manifest_digest", value="e" * 64), "approval-target-mismatch"),
    ("digest-not-frozen", _edits(*(_set("evidence", key, "manifest_digest", value="e" * 64)
                                   for key in ("target", "opt_in", "approval"))), "manifest-digest-not-frozen"),
    ("receipt-revision", _edits(*(_set("evidence", "receipts", p, "revision", value="e" * 40) for p in PROVIDERS)),
     "receipt-revision-mismatch"),
    ("control-not-clean", _edits(*(_set("evidence", "receipts", p, "control", "control_id", value="seeded-defect")
                                   for p in PROVIDERS)), "control-not-frozen-clean"),
    *((f"origin-fixture:{p}", _set("evidence", "receipts", p, "origin", value="fixture"), "readiness-not-qualified")
      for p in PROVIDERS),
    *((f"manifest-rehearsal:{p}", _set("evidence", "receipts", p, "env_manifest", "origin", value="rehearsal"),
       "readiness-not-qualified") for p in PROVIDERS),
    ("pair-absent", _set("pair", value=None), "pair"),
    ("pair-unreadable", _set("pair", value=b"[]"), "pair-invalid:pair"),
    ("pair-nan", _set("pair", "repo", value=float("nan")), "pair-invalid:pair"),
    ("pair-extra-key", _set("pair", "note", value="x"), "pair-invalid:pair"),
    ("repo-empty", _set("pair", "repo", value=""), "pair-invalid:repo"),
    ("arms-unknown-provider", _set("pair", "arms", "other-cloud", value={}), "pair-invalid:arms"),
    *((f"arm:{p}", _drop("pair", "arms", p), f"arm:{p}") for p in PROVIDERS),
    *((f"arm-extra:{p}", _set("pair", "arms", p, "yes", value=True), f"pair-invalid:{p}") for p in PROVIDERS),
    *((f"arm-relative-root:{p}", _set("pair", "arms", p, "work_root", value="arms"), f"pair-invalid:{p}")
      for p in PROVIDERS),
    *((f"capabilities:{p}", _drop("pair", "arms", p, "capabilities"), f"capabilities:{p}") for p in PROVIDERS),
    *((f"capabilities-refused:{p}", _set("pair", "arms", p, "capabilities", value={"items": 1, "data": 1}),
       f"capabilities-refused:{p}") for p in PROVIDERS),
    ("ledger-absent", _set("ledger", value=None), "ledger-dir"),
    ("ledger-production", _set("ledger", value="production/ledger"), "ledger-not-isolated"),
    ("ledger-receipt-root", _set("ledger", value=f"{CLAUDE}/evidence_root/ledger"), "ledger-not-isolated"),
    ("ledger-file", _set("ledger", value="pair.json"), "ledger-invalid"),
    ("ledger-symlink", _set("ledger", value="link"), "ledger-invalid"),
    ("ledger-symlink-slash", _set("ledger", value="link/"), "ledger-invalid"),
    ("ledger-symlink-slash-to-dir", _local(_mkdir("elsewhere"), _set("ledger", value="link/")), "ledger-invalid"),
    ("ledger-parent-missing", _set("ledger", value="missing_parent/ledger"), "ledger-invalid"),
    ("receipt-root-loop", _receipt_root_loop, "readiness-not-qualified"),
    ("receipt-root-nul", _set("evidence", "receipts", CLAUDE, "paths", "workspace_root", value="/a\0b"),
     "readiness-not-qualified"),
    ("all-valid-launch", _set("transports", value=hosted.production_transports), "transports-unavailable"),
    ("ledger-used", _seed_ledger, "ledger-used"),
    ("ledger-used-dotdot", _dotdot_used_ledger, "ledger-used"),
    ("transports-raise", _local(_set("transports", value=_raises)), "transports-unavailable"),
    *((f"profile-unbound:{p}", _local(_set("pair", "arms", p, "model", value="unadvertised")),
       f"profile-unbound:{p}") for p in PROVIDERS),
    *((f"work-root-{kind}:{p}", _local(_work_root(p, kind)), f"work-root-not-fresh:{p}")
      for p in PROVIDERS for kind in ("non-empty", "symlink", "config", "ledger", "receipt", "production")),
    *((f"work-root-dotdot-{kind}:{p}", _local(_dotdot_work_root(p, kind)), f"work-root-not-fresh:{p}")
      for p in PROVIDERS for kind in ("receipt", "production")),
    (f"ping:{CLAUDE}", _local(lambda case: setattr(case["cli"], "missing", True)), f"stop-capability-unreachable:{CLAUDE}"),
    (f"ping:{CURSOR}", _local(lambda case: case["api"].fail_next("GET", "/v1/environments", 401)),
     f"stop-capability-unreachable:{CURSOR}"),
]
GATED = (
    "launch-not-requested", "transports-unavailable", "ledger-used", "profile-unbound", "work-root-not-fresh",
    "meter-not-live", "stop-capability-unreachable",
)


@pytest.mark.parametrize("edit,expected", [case[1:] for case in REFUSALS], ids=[case[0] for case in REFUSALS])
def test_missing_input_cannot_launch(tmp_path, monkeypatch, capsys, request, edit, expected):
    evidence, env = request.getfixturevalue("trial_evidence"), request.getfixturevalue("trial_env")
    def forbidden(*args, **kwargs):
        pytest.fail("constructed a runner, meter, ledger or transport")

    with CursorApiFake() as api:
        case = _case(tmp_path, evidence, api)
        case["transports"] = forbidden
        (tmp_path / "link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
        if edit is None:
            argv = []
        else:
            edit(case)
            argv = _argv(case)
        inputs = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
        entries = sorted(tmp_path.rglob("*"))
        guarded = [(TrialLedger, "__init__"), (HostedPairArms, "launch")]
        if not case["local"]:
            guarded += [
                (ClaudeCloudRunner, "__init__"), (CursorCloudRunner, "__init__"), (LiveMeter, "__init__"),
                (HostedPairArms, "__init__"), (socket.socket, "connect"), (subprocess, "Popen"),
                (urllib.request, "urlopen"),
            ]
        with monkeypatch.context() as patch:
            for owner, name in guarded:
                patch.setattr(owner, name, forbidden)
            assert hosted.main(argv, transports=case["transports"], env=env, clock=lambda: FIXTURE_NOW) == 1
        assert ("POST", "/v1/agents") not in [(r.method, r.path) for r in api.requests]
        assert case["cli"].launches == []
    out, err = capsys.readouterr()
    assert err == "" and out.endswith("\n") and out.count("\n") == 1 and out == redact(out)
    result = json.loads(out)
    assert result["decision"] == "no-go" and result["launch_permission"] == "none"
    assert expected in result["reasons"] + result["input_unknowns"]
    assert result["input_unknowns"] == [
        name for name in (*INPUT_UNKNOWNS, *hosted.HOSTED_UNKNOWNS) if name in result["input_unknowns"]
    ]
    if edit is None:
        assert tuple(result["input_unknowns"]) == INPUT_UNKNOWNS + hosted.HOSTED_UNKNOWNS
    if expected.split(":")[0] in GATED:
        assert result["reasons"] == [expected] and result["input_unknowns"] == []
    else:
        assert "transports-unavailable" not in result["reasons"]
    assert {path: path.read_bytes() for path in tmp_path.glob("*.json")} == inputs
    assert sorted(tmp_path.rglob("*")) == entries


class _Crash(BaseException):
    pass


def _launch_local(tmp_path, request, *, read=lambda case, provider, call: _reader(provider)(), browser=True,
                  setup=None, runs=1):
    evidence, env = request.getfixturevalue("trial_evidence"), request.getfixturevalue("trial_env")
    capsys = request.getfixturevalue("capsys")
    signals = dict.fromkeys(REQUIRED_BROWSER_SIGNALS, MEASURED)
    report = _canonical(dict(kind="browser", expected=[], observed=[], instrumentation=signals))

    with CursorApiFake() as api:
        case = _case(tmp_path, evidence, api)
        case["calls"] = calls = dict.fromkeys(PROVIDERS, 0)

        def counted(provider):
            def reading():
                calls[provider] += 1
                return read(case, provider, calls[provider])
            return reading

        case["readers"] = {p: counted(p) for p in PROVIDERS}
        case["pair"]["arms"][CLAUDE]["environment"] = MACHINE
        case["pair"]["arms"][CURSOR]["environment"] = RECORDED_ENV_ID
        cli = case["cli"]
        cli.chunks.extend([f"{report}\n{_canonical(DONE)}".encode(), None])

        def sleep(seconds):
            if not api._agents:
                return
            agent = [*api._agents][-1]
            lines = [report, _canonical(DONE)] if browser else [_canonical(DONE)]
            text = "\n".join(f"{OBSERVATION_PREFIX} {line}" for line in lines)
            api.set_run_status(agent, "FINISHED")
            api.set_conversation(agent, [dict(id="m1", type="assistant_message", text=text)])

        if setup is not None:
            setup(case)
        local = _local_transports(api, cli, case["readers"], case["roots"])

        def transports(pair, env):
            case["built"] = local(pair, env)
            return case["built"]

        case["runs"], case["launch_counts"] = [], []
        for _ in range(runs):
            try:
                code = hosted.main(_argv(case), transports=transports, env=env, clock=lambda: FIXTURE_NOW, sleep=sleep)
            except _Crash:
                code = "crash"
            case["runs"].append((code, *capsys.readouterr()))
            posts = [r for r in api.requests if (r.method, r.path) == ("POST", "/v1/agents")]
            case["launch_counts"].append((len(posts), len(cli.launches)))
        case["posts"] = posts
        case["requests"] = list(api.requests)
        case["agents"] = [*api._agents]
    return case


def _record(tmp_path):
    path = tmp_path / "ledger" / "pair-record.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return json.loads(path.read_text())


@pytest.mark.parametrize("variant", ["returned", "cursor-no-browser", "record-symlink", "ledger-dotdot-slash"])
def test_local_pair_launches_and_writes_record(tmp_path, request, variant):
    def setup(case):
        if variant == "ledger-dotdot-slash":
            (tmp_path / "ledger").mkdir(mode=0o700)
            (tmp_path / "plain").mkdir()
            case["ledger"] = "plain/../ledger/"
        if variant == "record-symlink":
            (tmp_path / "ledger").mkdir(mode=0o700)
            (tmp_path / "ledger" / "pair-record.json").symlink_to(tmp_path / "elsewhere")

    case = _launch_local(tmp_path, request, browser=variant != "cursor-no-browser", setup=setup)
    [(code, out, err)] = case["runs"]
    path = tmp_path / "ledger" / "pair-record.json"
    if variant == "record-symlink":
        assert (code, out, err) == (2, "", "unsafe hosted pair record\n")
        assert path.is_symlink() and not (tmp_path / "elsewhere").exists()
        return
    data = _record(tmp_path)
    assert err == "" and out == path.read_text() + "\n"
    assert data["launch_authority"] == data["routing_authority"] == "none"
    assert len(case["posts"]) == 1 and len(case["cli"].launches) == 1
    assert TrialLedger(tmp_path / "ledger").snapshot().total_attempts == 2
    assert case["calls"] == dict.fromkeys(PROVIDERS, 3)
    outcome = "bad_evidence" if variant == "cursor-no-browser" else "returned"
    assert data["stages"] == {CLAUDE: ["reserved", "launched", "returned"], CURSOR: ["reserved", "launched", outcome]}
    assert code == (1 if variant == "cursor-no-browser" else 0)


def _replace_binding(case, provider, change):
    root = Path(case["pair"]["arms"][provider]["work_root"])
    if change == "file":
        root.mkdir(parents=True)
        (root / "old").touch()
    elif change == "symlink":
        root.parent.mkdir(parents=True, exist_ok=True)
        root.symlink_to(case["tmp"] / "elsewhere", target_is_directory=True)
    else:
        runner = case["built"].runners[provider]
        runner.config = replace(runner.config, work_root=case["tmp"] / "other")


@pytest.mark.parametrize("change", ["file", "symlink", "config"])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_binding_replaced_before_runner_launch_is_charged_and_stops(tmp_path, request, provider, change):
    reservation_probe = {CLAUDE: 2, CURSOR: 3}[provider]

    def read(case, reader, call):
        if reader == CLAUDE and call == reservation_probe:
            _replace_binding(case, provider, change)
        return _reader(reader)()

    case = _launch_local(tmp_path, request, read=read, runs=2)
    (code, out, err), (rerun, again, rerun_err) = case["runs"]
    assert (code, err, rerun, rerun_err) == (1, "", 1, "")
    assert not case["posts"]
    assert len(case["cli"].launches) == (provider == CURSOR)
    data = _record(tmp_path)
    assert data["launch_authority"] == data["routing_authority"] == "none"
    if provider == CLAUDE:
        assert data["stages"] == {CLAUDE: ["reserved", "failed_start"], CURSOR: ["not_launched"]}
        assert data["spend"]["reserved_worst_case"] == {CLAUDE: "1", CURSOR: "0", "total": "1"}
    else:
        assert data["stages"] == {CLAUDE: ["reserved", "launched", "returned"], CURSOR: ["reserved", "failed_start"]}
        assert data["spend"]["reserved_worst_case"] == {CLAUDE: "1", CURSOR: "1", "total": "2"}
    assert TrialLedger(tmp_path / "ledger").snapshot().stopped
    result = json.loads(again)
    assert result["reasons"] == ["ledger-used"] and result["launch_permission"] == "none"


def _cursor_reading(*, source=LIVE, raises=False, **fields):
    def read(case, provider, call):
        if provider != CURSOR:
            return _reader(provider)()
        if raises:
            raise OSError("meter offline")
        return _reader(CURSOR, **fields)()[0], source
    return read


STATIC_METER_READS = {
    "missing": dict(setup=lambda case: case["readers"].pop(CURSOR)),
    "stale": dict(read=_cursor_reading(observed_at=FIXTURE_NOW - 301)),
    "untrusted": dict(read=_cursor_reading(source=CURSOR_UNOFFICIAL)),
    "exhausted": dict(read=_cursor_reading(used=1)),
    "raises": dict(read=_cursor_reading(raises=True)),
    "fresh": {},
    "stale-after-entry": dict(
        read=lambda case, p, call: _reader(p, observed_at=FIXTURE_NOW - 301 * (p == CLAUDE and call > 1))(),
    ),
}


@pytest.mark.parametrize("reader", STATIC_METER_READS)
def test_static_meter_record_is_not_live(tmp_path, request, reader):
    case = _launch_local(tmp_path, request, **STATIC_METER_READS[reader])
    assert case["evidence"]["meter"] == {"available": True, "trustworthy": True}
    [(code, out, err)] = case["runs"]
    assert err == ""
    if reader == "fresh":
        assert code == 0 and len(case["posts"]) == 1 and len(case["cli"].launches) == 1
        assert _record(tmp_path)["stages"] == dict.fromkeys(PROVIDERS, ["reserved", "launched", "returned"])
        return
    assert code == 1 and not case["posts"] and case["cli"].launches == []
    if reader == "stale-after-entry":
        assert TrialLedger(tmp_path / "ledger").snapshot().total_attempts == 0
        data = _record(tmp_path)
        assert data["stages"] == dict.fromkeys(PROVIDERS, ["not_launched"])
        assert data["reasons"][CLAUDE] == ["preflight-not-allowed"]
        return
    assert json.loads(out)["reasons"] == ["meter-not-live"]
    assert not (tmp_path / "ledger").exists()


def _replay(case, provider):
    _, auth, _, _ = _load_evidence(case["evidence"])
    cost = validate_preflight(auth).budget.provider_caps[provider]
    launcher = FakeLauncher()
    decision = TrialLedger(case["tmp"] / "ledger").launch(auth, launcher, provider=provider, worst_case_cost=cost)
    return decision, len(launcher.calls)


def _assert_rerun_refused(case):
    code, out, err = case["runs"][1]
    result = json.loads(out)
    assert (code, err, result["reasons"], result["launch_permission"]) == (1, "", ["ledger-used"], "none")
    assert case["launch_counts"][1] == case["launch_counts"][0]


def _assert_no_further_start(case, refusal=("trial-stopped",)):
    _assert_rerun_refused(case)
    for provider in PROVIDERS:
        decision, calls = _replay(case, provider)
        assert (decision.allowed, decision.reasons, calls) == (False, refusal, 0)
    assert TrialLedger(case["tmp"] / "ledger").snapshot().start_refusal == refusal


def _at_claude_read(call, action):
    def read(case, provider, seen):
        if provider == CLAUDE and seen == call:
            action(case)
        return _reader(provider)()
    return read


def _sigint(case):
    os.kill(os.getpid(), signal.SIGINT)


def _interrupt_claude_poll(case):
    def poll(index):
        _sigint(case)
        return b""

    case["cli"].chunks = SimpleNamespace(pop=poll)


def _crash(*args, **kwargs):
    raise _Crash


def _crash_claude_launch(case):
    build = case["cli"].runner

    def runner(root):
        built = build(root)
        built._run_pty = _crash
        return built

    case["cli"].runner = runner


def test_local_transports_receive_identical_blind_work(tmp_path, request, monkeypatch):
    prepared = []
    real_prepare = hosted.prepare

    def prepare(*args, **kwargs):
        prepared.append(real_prepare(*args, **kwargs))
        return prepared[-1]

    monkeypatch.setattr(hosted, "prepare", prepare)
    case = _launch_local(tmp_path, request, runs=2)
    [payload] = [p.payload for p in prepared]
    cli, [post] = case["cli"], case["posts"]
    [argv] = cli.launches
    brief = post.json_body["prompt"]["text"]
    assert brief == argv[argv.index("--cloud") + 1]
    assert brief.split("\n", 1)[1] == _canonical(payload)
    assert post.json_body["repos"][0]["startingRef"] == case["evidence"]["target"]["revision"]
    gets = {r.path for r in case["requests"] if r.method == "GET"}
    assert any(re.fullmatch(r"/v1/agents/[^/]+/runs/[^/]+", path) for path in gets)
    assert any(re.fullmatch(r"/v0/agents/[^/]+/conversation", path) for path in gets)
    assert cli.chunks == [None] and any("-p" in call for call in cli.calls)
    assert case["built"].runners[CLAUDE].status("session_trial") == "ended"
    data = _record(tmp_path)
    assert data["stages"] == dict.fromkeys(PROVIDERS, ["reserved", "launched", "returned"])
    assert case["runs"][0][0] == 0
    _assert_rerun_refused(case)


INTERRUPTIONS = {
    "sigint-first-arm": dict(read=_at_claude_read(2, _sigint)),
    "sigint-between-arms": dict(read=_at_claude_read(3, _sigint)),
    "sigint-during-claude-work": dict(setup=_interrupt_claude_poll),
    "crash-after-launch": dict(read=_at_claude_read(3, _crash)),
    "crash-before-launch": dict(setup=_crash_claude_launch),
}


@pytest.mark.parametrize("interruption", INTERRUPTIONS)
def test_one_launch_per_arm_across_interruption(tmp_path, request, interruption):
    case = _launch_local(tmp_path, request, runs=2, **INTERRUPTIONS[interruption])
    posts, launches = case["launch_counts"][-1]
    assert posts <= 1 and launches <= 1
    if interruption == "sigint-during-claude-work":
        data = _record(tmp_path)
        assert (posts, launches) == (0, 1)
        assert data["stages"] == {CLAUDE: ["reserved", "launched", "stopped"], CURSOR: ["not_launched"]}
        assert data["shutdown"]["stop_confirmed"][CLAUDE] is True
        _assert_no_further_start(case)
        return
    if interruption.startswith("sigint"):
        interrupted = CLAUDE if interruption == "sigint-first-arm" else CURSOR
        data = _record(tmp_path)
        assert (posts, launches) == ((0, 0) if interrupted == CLAUDE else (0, 1))
        assert data["stages"][interrupted] == ["not_launched"]
        assert data["reasons"][interrupted] == ["operator_cancelled"]
        assert data["shutdown"]["stop_confirmed"][interrupted] is None
        assert TrialLedger(tmp_path / "ledger").snapshot().total_attempts == launches
        _assert_no_further_start(case)
        return
    assert case["runs"][0][0] == "crash"
    _assert_rerun_refused(case)
    decision, calls = _replay(case, CLAUDE)
    assert (decision.allowed, calls) == (False, 0)
    assert decision.reasons == ("provider-cap-exceeded", "provider-limit-reached")
    first, first_calls = _replay(case, CURSOR)
    second, second_calls = _replay(case, CURSOR)
    assert (first.allowed, first_calls, second.allowed, second_calls) == (True, 1, False, 0)
    assert "provider-limit-reached" in second.reasons


FAILED_STARTS = {
    CLAUDE: dict(setup=lambda case: setattr(case["cli"], "code", 1)),
    CURSOR: dict(read=_at_claude_read(3, lambda case: case["api"].fail_next("POST", "/v1/agents", 500))),
}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_failed_start_is_charged_without_retry_or_fallback(tmp_path, request, provider):
    case = _launch_local(tmp_path, request, runs=2, **FAILED_STARTS[provider])
    assert case["launch_counts"][-1] == ((0, 1) if provider == CLAUDE else (1, 1))
    data = _record(tmp_path)
    assert data["stages"][provider] == ["reserved", "failed_start"]
    assert data["reasons"][provider] == ["launch-failed"]
    spent = {CLAUDE: "1", CURSOR: "0", "total": "1"} if provider == CLAUDE else {CLAUDE: "1", CURSOR: "1", "total": "2"}
    assert data["spend"]["reserved_worst_case"] == spent
    assert safe_summary(TrialLedger(tmp_path / "ledger").snapshot())["attempts"]["failed_starts"] == 1
    assert case["runs"][0][0] == 1
    _assert_no_further_start(case)


def _done_only(case):
    case["cli"].chunks[:] = [_canonical(DONE).encode(), None]


@pytest.mark.parametrize("fault", ["receipt", "browser"])
def test_bad_first_receipt_blocks_second_start_and_reconstruction(tmp_path, request, fault):
    setup = _done_only if fault == "browser" else lambda case: setattr(case["cli"], "machine", "other")
    case = _launch_local(tmp_path, request, runs=2, setup=setup)
    data = _record(tmp_path)
    assert data["stages"] == {CLAUDE: ["reserved", "launched", "bad_evidence"], CURSOR: ["not_launched"]}
    assert not case["posts"] and data["shutdown"]["stop_confirmed"][CLAUDE] is True
    assert case["runs"][0][0] == 1
    _assert_no_further_start(case)


def _cursor_at_reservation(**fault):
    faulty = _cursor_reading(**fault)
    return lambda case, provider, call: faulty(case, provider, call) if call == 3 else _reader(provider)()


UNKNOWN_SPEND = {
    "missing": lambda case, provider, call: None if provider == CURSOR and call == 3 else _reader(provider)(),
    "stale": _cursor_at_reservation(observed_at=FIXTURE_NOW - 301),
    "raises": _cursor_at_reservation(raises=True),
    "exhausted": _cursor_at_reservation(used=1),
}


@pytest.mark.parametrize("reading", UNKNOWN_SPEND)
def test_unknown_remaining_spend_blocks_second_start_and_reconstruction(tmp_path, request, reading):
    case = _launch_local(tmp_path, request, runs=2, read=UNKNOWN_SPEND[reading])
    data = _record(tmp_path)
    assert data["stages"] == {CLAUDE: ["reserved", "launched", "returned"], CURSOR: ["not_launched"]}
    assert data["reasons"][CURSOR] == ["preflight-not-allowed"]
    assert data["shutdown"]["stop_confirmed"][CLAUDE] is True
    assert not case["posts"] and case["runs"][0][0] == 1
    _assert_no_further_start(case)


def test_unconfirmed_stop_blocks_further_starts_and_reconstruction(tmp_path, request):
    case = _launch_local(tmp_path, request, runs=2, setup=lambda case: setattr(case["cli"], "stop_error", True))
    data = _record(tmp_path)
    assert data["shutdown"]["stop_confirmed"][CLAUDE] is False
    assert data["shutdown"]["escalation_required"] is True and data["shutdown"]["unconfirmed_stop_count"] == 1
    assert data["stages"] == {CLAUDE: ["reserved", "launched", "collection_fault"], CURSOR: ["not_launched"]}
    assert not case["posts"] and case["runs"][0][0] == 1
    assert TrialLedger(tmp_path / "ledger").snapshot().unconfirmed_stops
    _assert_no_further_start(case)


def test_launch_refused_after_prepare_writes_no_ledger(tmp_path, capsys, request, monkeypatch):
    evidence, env = request.getfixturevalue("trial_evidence"), request.getfixturevalue("trial_env")
    prepared = []
    real_prepare = hosted.prepare

    def prepare(*args, **kwargs):
        prepared.append(real_prepare(*args, **kwargs))
        return prepared[-1]

    monkeypatch.setattr(hosted, "prepare", prepare)
    with CursorApiFake() as api:
        case = _case(tmp_path, evidence, api)
        transports = _local_transports(api, case["cli"], case["readers"], case["roots"])
        clock = lambda: FIXTURE_NOW + (4000 if prepared else 0)
        code = hosted.main(_argv(case), transports=transports, env=env, clock=clock)
        posts = [r for r in api.requests if (r.method, r.path) == ("POST", "/v1/agents")]
    out, err = capsys.readouterr()
    result = json.loads(out)
    assert code == 1 and err == "" and len(prepared) == 1
    assert not posts and case["cli"].launches == []
    assert result["decision"] == "no-go" and "readiness-not-qualified" in result["reasons"]
    assert not (tmp_path / "ledger").exists()


def test_cli_offers_no_approval_flags(tmp_path, capsys, monkeypatch):
    actions = hosted._parser()._actions
    options = {option for action in actions for option in action.option_strings}
    assert options == {"-h", "--help", "--evidence", "--pair", "--ledger-dir", "--launch"}
    authority = re.compile("approv|confirm|meter|receipt|quota|cap|yes|force|skip|synthetic|auto|token")
    assert not [name for name in options | {action.dest for action in actions} if authority.search(name)]
    assert next(action for action in actions if "--launch" in action.option_strings).nargs == 0

    def forbidden(*args, **kwargs):
        pytest.fail("constructed a transport")

    secret = "sk-private-argument"
    for argv in (
        ["--approve"], ["--yes"], ["--meter", secret], ["--cap", "1"], [secret], ["--launch=1"],
        ["--ev", str(tmp_path / secret)], ["--evidence"],
    ):
        with pytest.raises(SystemExit) as exit_info:
            hosted.main(argv, transports=forbidden, env={}, clock=lambda: FIXTURE_NOW)
        out, err = capsys.readouterr()
        assert exit_info.value.code == 2 and out == ""
        assert err == "usage: qa_hosted_pair.py [--evidence FILE] [--pair FILE] [--ledger-dir DIR] [--launch]\n"
    for name in ("APPROVE", "APPROVED", "CAPS", "QUOTA", "STOP_CONFIRMED"):
        monkeypatch.setenv(f"FACTORY_QA_{name}", "1")
        monkeypatch.setenv(f"QA_TRIAL_{name}", "1")
    monkeypatch.setenv("QA_TRIAL_METER", "live")
    monkeypatch.setenv("QA_TRIAL_RECEIPTS", str(tmp_path))
    assert hosted.main(["--launch"], transports=forbidden, clock=lambda: FIXTURE_NOW) == 1
    result = json.loads(capsys.readouterr().out)
    assert tuple(result["input_unknowns"]) == INPUT_UNKNOWNS + hosted.HOSTED_UNKNOWNS
    assert result["decision"] == "no-go" and result["launch_permission"] == "none"
    assert list(tmp_path.iterdir()) == []


def _run_script(root, *args):
    state = root / "state"
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(root / "home"), "ORCH_STATE_DIR": str(state),
        "ORCH_DB": str(state / "orch.db"), "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [sys.executable, "-B", "-c", AUDIT_WRAPPER, hosted.__file__, *args],
        cwd=root / "home", env=env, capture_output=True, text=True, timeout=60,
    )


def test_default_invocation_cannot_launch(request):
    sandbox, evidence = request.getfixturevalue("trial_sandbox"), request.getfixturevalue("trial_evidence")
    for arm in evidence["receipts"].values():
        arm["recorded_at"] = time.time() - 60
    paths = {name: sandbox / "home" / f"{name}.json" for name in ("evidence", "pair")}
    paths["evidence"].write_text(json.dumps(evidence))
    paths["pair"].write_text(json.dumps({"repo": "example/repo", "arms": {p: _arm(sandbox, p) for p in PROVIDERS}}))
    inputs = [f"--{name}={path}" for name, path in paths.items()] + [f"--ledger-dir={sandbox / 'ledger'}"]
    before = _snapshot(sandbox)
    for args, reasons, unknowns in (
        ((), None, INPUT_UNKNOWNS + hosted.HOSTED_UNKNOWNS),
        (inputs, ["launch-not-requested"], ()),
        ([*inputs, "--launch"], ["transports-unavailable"], ()),
    ):
        proc = _run_script(sandbox, *args)
        assert (proc.returncode, proc.stderr) == (1, "")
        out = proc.stdout.strip()
        assert out == redact(out) and "\n" not in out
        result = json.loads(out)
        assert result["decision"] == "no-go" and result["launch_permission"] == "none"
        assert tuple(result["input_unknowns"]) == unknowns
        if reasons is not None:
            assert result["reasons"] == reasons
    assert _snapshot(sandbox) == before


def _spied_launch(tmp_path, request, monkeypatch, *, setup=None, runs=1, browser=True):
    spy = SimpleNamespace(prepared=[], records=[])
    real_prepare, real_of = hosted.prepare, PairRecord.of
    monkeypatch.setattr(hosted, "prepare", lambda *a, **k: spy.prepared.append(real_prepare(*a, **k)) or spy.prepared[-1])
    monkeypatch.setattr(PairRecord, "of", lambda *a, **k: spy.records.append(real_of(*a, **k)) or spy.records[-1])
    case = _launch_local(tmp_path, request, setup=setup, runs=runs, browser=browser)
    case["spy"] = spy
    return case


def _terminal_unread(monkeypatch):
    real_status, real_observe = CursorCloudRunner.status, HostedPairArms.observe
    terminal = set()

    def observe(self, provider, arm_id):
        seen = real_observe(self, provider, arm_id)
        if provider == CURSOR and seen.state != "running":
            terminal.add(arm_id)
        return seen

    monkeypatch.setattr(HostedPairArms, "observe", observe)
    monkeypatch.setattr(
        CursorCloudRunner, "status", lambda self, arm_id: "running" if arm_id in terminal else real_status(self, arm_id),
    )


RETURNED_PAIR = dict.fromkeys(PROVIDERS, ["reserved", "launched", "returned"])
RECORD_VARIANTS = {
    "returned": dict(
        code=0, stages=RETURNED_PAIR, browser=dict.fromkeys(PROVIDERS, "verified"), served=PROVIDERS,
        shutdown={"stop_confirmed": dict.fromkeys(PROVIDERS), "terminal_confirmed": TERMINAL,
                  "escalation_required": False, "unconfirmed_stop_count": 0},
    ),
    "bad-evidence": dict(
        code=1, stages={CLAUDE: RETURNED_PAIR[CLAUDE], CURSOR: ["reserved", "launched", "bad_evidence"]},
        browser={CLAUDE: "verified", CURSOR: "unverified"}, served=PROVIDERS,
        shutdown={"stop_confirmed": TERMINAL, "terminal_confirmed": TERMINAL,
                  "escalation_required": False, "unconfirmed_stop_count": 0},
    ),
    "unconfirmed-stop": dict(
        code=1, stages={CLAUDE: ["reserved", "launched", "collection_fault"], CURSOR: ["not_launched"]},
        browser=dict.fromkeys(PROVIDERS, "not_observed"), served=(),
        shutdown={"stop_confirmed": {CLAUDE: False, CURSOR: None}, "terminal_confirmed": {CLAUDE: False, CURSOR: None},
                  "escalation_required": True, "unconfirmed_stop_count": 1},
    ),
    "terminal-unread": dict(
        code=1, stages=RETURNED_PAIR, browser=dict.fromkeys(PROVIDERS, "verified"), served=PROVIDERS,
        shutdown={"stop_confirmed": dict.fromkeys(PROVIDERS), "terminal_confirmed": {CLAUDE: True, CURSOR: False},
                  "escalation_required": True, "unconfirmed_stop_count": 0},
    ),
}


@pytest.mark.parametrize("variant", RECORD_VARIANTS)
def test_pair_record_is_private_and_redacted(tmp_path, request, monkeypatch, variant):
    expected = RECORD_VARIANTS[variant]
    if variant == "terminal-unread":
        _terminal_unread(monkeypatch)
    setup = (lambda case: setattr(case["cli"], "stop_error", True)) if variant == "unconfirmed-stop" else None
    case = _spied_launch(tmp_path, request, monkeypatch, setup=setup, browser=variant != "bad-evidence")
    [(code, out, err)] = case["runs"]
    ledger = tmp_path / "ledger"
    assert (code, err) == (expected["code"], "")
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o700
    assert out == (ledger / "pair-record.json").read_text() + "\n"
    data = _record(tmp_path)

    assert redact(out) == out.replace('_authority":"none"', '_authority":[redacted]')
    assert not _PRIVATE_PATH.search(out) and not _UNGROUPED_HEX.search(out)
    [prepared] = case["spy"].prepared
    for private in (str(tmp_path), "session_trial", MACHINE, RECORDED_ENV_ID, _canonical(prepared.payload),
                    *case["agents"]):
        assert private not in out

    digest = hashlib.sha256(_canonical(prepared.payload).encode()).hexdigest()
    assert data["assignment"] == {
        "order": list(PROVIDERS), "lane_ids": {p: f"lane-{p}" for p in PROVIDERS},
        "payload_digest": bytes.fromhex(digest).hex(":", 8),
    }
    for provider in PROVIDERS:
        served = data["served_profile"][provider]
        if provider in expected["served"]:
            assert served["model"] == PINS[provider] and served["platform_attributed"] is True
        else:
            assert served is None
    assert data["stages"] == expected["stages"]
    assert data["browser_evidence"] == expected["browser"]
    launched = {p: str(int(steps[0] == "reserved")) for p, steps in expected["stages"].items()}
    total = str(sum(map(int, launched.values())))
    assert data["spend"] == {"reserved_worst_case": {**launched, "total": total}, "measured": "unknown"}
    assert data["shutdown"] == expected["shutdown"]


def _authority_values(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in AUTHORITY_FIELDS:
                yield key, item
            yield from _authority_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _authority_values(item)


def _seed_production(request):
    env = request.getfixturevalue("trial_env")
    production = Path(env["ORCH_STATE_DIR"])
    production.mkdir()
    (production / "orch.db").write_bytes(b"SQLite format 3\x00private-queue")
    (production / "queue.jsonl").write_text('{"job":"private"}\n')
    env["ORCH_DB"] = str(production / "orch.db")
    return [production, Path(env["HOME"])]


def test_successful_pair_grants_no_routing_authority(tmp_path, request, monkeypatch):
    state = _seed_production(request)
    before = [_snapshot(root) for root in state]
    case = _spied_launch(tmp_path, request, monkeypatch, runs=2)
    (code, out, err), (rerun, again, rerun_err) = case["runs"]
    assert (code, err, rerun, rerun_err) == (0, "", 1, "")
    data = json.loads(out)
    assert data["routing_authority"] == data["launch_authority"] == "none"
    assert not [item for item in _authority_values(data) if item[1]]
    [record] = case["spy"].records
    for name in ("routing_authority", "launch_authority"):
        with pytest.raises(ValueError, match="init=False"):
            replace(record, **{name: "allowed"})
    assert [_snapshot(root) for root in state] == before
    result = json.loads(again)
    assert result["decision"] == "no-go" and result["reasons"] == ["ledger-used"]
    assert result["launch_permission"] == "none"
    assert len(case["posts"]) == 1 and len(case["cli"].launches) == 1
    assert TrialLedger(tmp_path / "ledger").snapshot().total_attempts == 2


AUDIT = SimpleNamespace(active=False, allowed=(), events=[])
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_PATH_WRITES = {"os.mkdir": 0, "os.rename": (0, 1), "os.remove": 0, "os.rmdir": 0, "os.chmod": 0, "os.symlink": 1,
                "os.link": (0, 1), "os.truncate": 0, "os.utime": 0, "shutil.rmtree": 0}
_FORBIDDEN_EVENTS = ("sqlite3.", "subprocess.", "os.system", "os.exec", "os.posix_spawn", "os.fork", "os.spawn",
                     "webbrowser.")


def _audit(event, args):
    if not AUDIT.active:
        return
    if event.startswith(_FORBIDDEN_EVENTS):
        AUDIT.events.append(event)
    elif event == "socket.connect":
        address = args[1]
        if not (isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1")):
            AUDIT.events.append(event)
    elif event == "open":
        path, mode, flags = args
        writing = (isinstance(mode, str) and set(mode) & set("wax+")) or (isinstance(flags, int) and flags & _WRITE_FLAGS)
        if writing and not isinstance(path, int):
            _audit_path(event, path)
    elif event in _PATH_WRITES:
        index = _PATH_WRITES[event]
        for i in index if isinstance(index, tuple) else (index,):
            if not isinstance(args[i], int):
                _audit_path(event, args[i])


def _audit_path(event, path):
    path = os.fsdecode(path)
    if path == "pair-record.json":  # the open audit event omits dir_fd, which PairRecord.write uses
        return
    absolute = Path(os.path.abspath(path))
    if not any(absolute == root or absolute.is_relative_to(root) for root in AUDIT.allowed):
        AUDIT.events.append(f"{event} {absolute}")


sys.addaudithook(_audit)


@pytest.mark.parametrize("variant", ["returned", "escalated"])
def test_hosted_pair_never_writes_production_state(tmp_path, request, monkeypatch, variant):
    state = _seed_production(request)
    before = [_snapshot(root) for root in state]
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    arms = tmp_path / "arms"
    allowed = (tmp_path / "ledger", arms, *(arms / p for p in PROVIDERS), tmp_path / "config", tmp_path / "cache")
    real_main = hosted.main

    def audited(*args, **kwargs):
        AUDIT.allowed, AUDIT.events, AUDIT.active = allowed, [], True
        try:
            return real_main(*args, **kwargs)
        finally:
            AUDIT.active = False

    monkeypatch.setattr(hosted, "main", audited)
    setup = (lambda case: setattr(case["cli"], "stop_error", True)) if variant == "escalated" else None
    case = _launch_local(tmp_path, request, setup=setup)
    [(code, out, err)] = case["runs"]
    assert (code, err) == ((0 if variant == "returned" else 1), "")
    assert json.loads(out)["shutdown"]["escalation_required"] == (variant == "escalated")
    assert AUDIT.events == []
    assert [_snapshot(root) for root in state] == before

    AUDIT.active = True
    try:
        (state[0] / "orch.db").open("ab").close()
        sqlite3.connect(":memory:").close()
    finally:
        AUDIT.active = False
    assert AUDIT.events[:2] == [f"open {state[0] / 'orch.db'}", "sqlite3.connect"]


def test_hosted_pair_import_boundary():
    forbidden = (
        "lib.dispatcher", "lib.dispatch", "lib.qa_cloud", "lib.github", "lib.linear", "lib.rule_engine",
        "lib.role_router", "lib.routing_settings", "lib.qa_mixed_policy", "lib.qa_provider_eval", "lib.waiter",
        "lib.job_run", "lib.schema", "lib.hold", "scripts.qa_provider_trial", "scripts.qa_matched_controls",
        "scripts.qa_matched_grade", "lib.qa_three_arm_eval", "sqlite3", "subprocess", "socket", "urllib", "http",
    )
    for module in (hosted, sys.modules[PairRecord.__module__]):
        tree = ast.parse(Path(module.__file__).read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
        assert not {name for name in imported if name.startswith(forbidden)}, module.__name__
        assert not {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} & AUTHORITY_FIELDS


def test_hosted_pair_doc_lists_codes():
    doc = (Path(hosted.ROOT) / "docs/architecture/qa-hosted-pair.md").read_text()
    codes = {
        *hosted.HOSTED_UNKNOWNS, "arm:<provider>", "capabilities:<provider>",
        "launch-not-requested", "transports-unavailable", "ledger-used", "ledger-invalid", "ledger-not-isolated",
        "pair-invalid:pair", "pair-invalid:repo", "pair-invalid:arms", "pair-invalid:<provider>",
        "capabilities-refused:<provider>", "profile-unbound:<provider>", "work-root-not-fresh:<provider>",
        "meter-not-live", "stop-capability-unreachable:<provider>", "preflight-not-allowed", "provider-limit-reached",
        "trial-stopped", "arm-already-attempted", "binding-mismatch:profile", "binding-mismatch:environment",
        "binding-mismatch:arm", "binding-mismatch:payload", "binding-mismatch:target", "binding-mismatch:work-root",
        "binding-mismatch:arm-id", "repo", "arms", "model", "effort", "environment", "work_root", "lane_id",
        "capabilities", "assignment", "served_profile", "stages", "browser_evidence", "spend", "shutdown", "reasons",
        "verified", "unverified", "not_observed", "measured", "stop_confirmed", "terminal_confirmed",
        "escalation_required", "unconfirmed_stop_count", "routing_authority", "launch_authority",
        "unsafe hosted pair record", "unsafe hosted pair assessment", "pair-record.json",
        "assess_neon_pair", "launch_authority", "claude-gemini-neon-clean-v1", "claude-cursor-clean-v1",
        "receipts", "target", "opt_in", "approval", "stop_capability", "meter", "teardown", "recorded_at", "result",
        "receipt:gemini-trial", "evidence-invalid:<name>", "opt-in-pair-mismatch", "approval-pair-mismatch",
        "stop-capability-pair-mismatch", "teardown-proof-missing", "teardown-proof-refused", "teardown-proof-stale",
        "teardown-proof-mismatch", "prepare_neon_pair", "NeonRefusal", "PreparedNeonPair", "input-unknown:<name>",
        "arm:<provider>", "ledger-dir", "meter-reader:<provider>", "payload-mismatch", "payload-unsafe",
        "MAX_ARM_TIMEOUT_SECONDS", "POLL_SECONDS", "DEFAULT_MAX_AGE_SECONDS", "launch_neon_pair", "launch-failed",
        "operator_cancelled", "total-limit-reached", "reconcile_pairs", "PairReconciliation", "functional-smoke",
        "recorded", "missing", "invalid", "record-unparseable", "record-pair-mismatch", "record-providers-mismatch",
        "record-authority-invalid",
    }
    for code in codes:
        assert f"`{code}`" in doc, code
    assert "\n| `pair` |" in doc
    neon = doc.split("## Gemini versus Claude assessment", 1)[1].split("\n## ", 1)[0]
    bullets = " ".join(neon.split("\n  ")).splitlines()
    binding = {"pair", "revision", "manifest_digest", "confirmed_providers"}
    for name, record in (("opt_in", PairOptIn), ("approval", PairBudgetApproval),
                         ("stop_capability", PairStopCapability)):
        line, = (text for text in bullets if text.startswith("- ") and f"`{name}`" in text.split(":", 1)[0])
        documented = set(re.findall(r"`(\w+)`", line)) & binding
        assert documented == binding & {field.name for field in dataclass_fields(record)}, name
    assert "\npython3 scripts/qa_hosted_pair.py --evidence FILE --pair FILE --ledger-dir DIR --launch\n" in doc
    assert "env -u ORCH_DB" not in doc


GEMINI = "gemini-trial"
GEMINI_ENV = "gemini-workspace"
NEON_READY = replace(READY, pair=NEON_PAIR.pair_id, providers=NEON_PAIR.providers)
NEON_READERS = {CLAUDE: READERS[CLAUDE], GEMINI: lambda: (FRESH, SOURCES["gemini"])}


def _gemini_arm(tmp_path, *, runner=None, bound=None, collector=None):
    if runner is None:
        workspace = TrialWorkspace(
            tmp_path / "gemini", tmp_path / "checkout", TARGET.revision, tmp_path / "client", tmp_path / "browser",
            reset_fixture=lambda: None, origin="http://127.0.0.1:8787/",
        )
        runner = GeminiTrialRunner(workspace, LocalProcessTransport(), tmp_path / "attempts")
    return PairArm(runner, None, None, bound or neon_profile(GEMINI_ENV), GEMINI_ENV, tmp_path / "gemini", "lane",
                   collector)


def _neon(local, gemini, readiness=NEON_READY, **kwargs):
    return HostedPairArms({CLAUDE: local.arms[CLAUDE], GEMINI: gemini}, target=TARGET, readiness=readiness,
                          repo="acme/app", pair=NEON_PAIR, **kwargs)


CLEAN_FAILED_START_RECORD = (
    '{"assignment":{"lane_ids":{"claude-cloud":"lane","cursor-cloud":"lane"},"order":["claude-cloud","cursor-cloud"],'
    '"payload_digest":"aaaaaaaaaaaaaaaa:aaaaaaaaaaaaaaaa:aaaaaaaaaaaaaaaa:aaaaaaaaaaaaaaaa"},'
    '"browser_evidence":{"claude-cloud":"not_observed","cursor-cloud":"not_observed"},"launch_authority":"none",'
    '"reasons":{"claude-cloud":["launch-failed"],"cursor-cloud":["pair-stopped"]},"routing_authority":"none",'
    '"served_profile":{"claude-cloud":null,"cursor-cloud":null},'
    '"shutdown":{"escalation_required":false,"stop_confirmed":{"claude-cloud":null,"cursor-cloud":null},'
    '"terminal_confirmed":{"claude-cloud":null,"cursor-cloud":null},"unconfirmed_stop_count":null},"spend":null,'
    '"stages":{"claude-cloud":["reserved","failed_start"],"cursor-cloud":["not_launched"]}}'
)


def test_pair_record_tags_only_the_neon_pair(local, tmp_path):
    def render(arms, providers):
        first, second = providers
        dispositions = {
            first: ArmDisposition("failed_start", ("launch-failed",)),
            second: ArmDisposition("not_launched", ("pair-stopped",)),
        }
        launch = PairLaunch((first,), dispositions)
        return PairRecord.of(launch, arms, payload_digest="a" * 64, terminal=arms.confirm_terminal()).render()

    neon = json.loads(render(_neon(local, _gemini_arm(tmp_path)), NEON_PAIR.providers))
    assert neon["pair"] == "claude-gemini-neon-clean-v1"
    assert neon["assignment"]["order"] == [CLAUDE, GEMINI]
    keyed = [neon["assignment"]["lane_ids"], neon["shutdown"]["stop_confirmed"],
             *(neon[name] for name in ("served_profile", "stages", "browser_evidence", "reasons"))]
    assert all(list(mapping) == [CLAUDE, GEMINI] for mapping in keyed)
    assert neon["stages"] == {CLAUDE: ["reserved", "failed_start"], GEMINI: ["not_launched"]}

    clean = render(local.pair, PROVIDERS)
    assert '"pair"' not in clean
    assert clean == CLEAN_FAILED_START_RECORD


def test_neon_pair_slot_rejects_cursor_runner_with_gemini_model(local, tmp_path):
    assert neon_profile(GEMINI_ENV).model == NEON_LOW
    _neon(local, _gemini_arm(tmp_path))
    claude, cursor = local.arms[CLAUDE], local.arms[CURSOR]
    for runner in (cursor.runner, claude.runner):
        with pytest.raises(ValueError, match="^wrong provider$"):
            _neon(local, _gemini_arm(tmp_path, runner=runner))
    gemini = _gemini_arm(tmp_path)
    for arms, pair in (({CLAUDE: claude}, NEON_PAIR), ({CLAUDE: claude, CURSOR: cursor}, NEON_PAIR),
                       ({CLAUDE: claude, GEMINI: gemini}, CLEAN_PAIR),
                       ({CLAUDE: claude, CURSOR: cursor, GEMINI: gemini}, NEON_PAIR)):
        with pytest.raises(ValueError, match="^expected one arm per trial provider$"):
            HostedPairArms(arms, target=TARGET, readiness=NEON_READY, repo="acme/app", pair=pair)
    assert not local.api.requests and not local.cli.launches


@pytest.mark.parametrize("provider", [CLAUDE, GEMINI])
@pytest.mark.parametrize("fault", [
    "missing", "raises", None, LIVE, CURSOR_UNOFFICIAL, "wrong-source",
    {"observed_at": 699}, {"observed_at": 1301}, {"used": 1}, {"resets_at": 1000},
])
def test_neon_meter_requires_live_claude_and_gemini_readings(provider, fault):
    def read():
        if fault == "raises":
            raise OSError
        if fault is None or isinstance(fault, str) and fault != "wrong-source":
            return None if fault is None else (FRESH, fault)
        if fault == "wrong-source":
            return FRESH, SOURCES["gemini"] if provider == CLAUDE else SOURCES["claude"]
        return replace(FRESH, **fault), NEON_READERS[provider]()[1]

    assert LiveMeter(NEON_READERS, pair=NEON_PAIR, clock=lambda: 1000).observe() == MeterObservation(True, True)
    readers = NEON_READERS.copy()
    if fault == "missing":
        del readers[provider]
    else:
        readers[provider] = read
    assert LiveMeter(readers, pair=NEON_PAIR, clock=lambda: 1000).observe() == MeterObservation(False, False)
    cursor_for_gemini = {CLAUDE: READERS[CLAUDE], CURSOR: READERS[CURSOR]}
    assert LiveMeter(cursor_for_gemini, pair=NEON_PAIR, clock=lambda: 1000).observe() == MeterObservation(False, False)
    assert LiveMeter(NEON_READERS, clock=lambda: 1000).observe() == MeterObservation(False, False)
    assert LiveMeter(READERS, clock=lambda: 1000).observe() == MeterObservation(True, True)


ATTEMPT = AttemptResult("gemini-trial-a", "lane", "a", "torn-down", "completed", 0, NEON_LOW, (), Path("/s"), True)


@pytest.mark.parametrize("change,platform,model", [
    ({}, True, True),
    ({"reported_model": "gemini-4-pro", "refusals": ("model-substituted",)}, True, False),
    ({"reported_model": None, "refusals": ("model-substituted",)}, True, False),
    ({"refusals": ("model-substituted",)}, True, False),
    ({"agent_id": "gemini-trial-b"}, False, False),
    ({"outcome": "timeout"}, False, False),
    ({"outcome": "cancelled", "reported_model": None}, False, False),
    ({"torn_down": False, "state": "shutdown-unknown"}, False, False),
    ({"returncode": 1}, False, False),
    ({"returncode": -9}, False, False),
    ({"returncode": None}, False, False),
    ({"returncode": False}, False, False),
])
def test_gemini_arm_qualifies_only_pinned_neon_low(local, tmp_path, monkeypatch, change, platform, model):
    pinned = neon_profile(GEMINI_ENV)
    unpinned = (replace(pinned, model="gemini-4-neon-high"), replace(pinned, model_kind=ALIAS),
                replace(pinned, effort="low", effort_kind=PIN), replace(pinned, params=(("effort", "low"),)))
    for bound in (*unpinned, neon_profile("another-workspace")):
        with pytest.raises(ValueError, match="^gemini-not-pinned$"):
            _neon(local, _gemini_arm(tmp_path, bound=bound))
    assert not any(qualify_neon_attempt(bound, ATTEMPT.agent_id, ATTEMPT).model_attributed for bound in unpinned)
    for bound in (replace(pinned, provider=CURSOR), replace(pinned, environment_fingerprint=""),
                  replace(pinned, environment_fingerprint="Z" * 16), replace(pinned, environment_fingerprint="a" * 17)):
        assert not qualify_neon_attempt(bound, ATTEMPT.agent_id, ATTEMPT).platform_attributed

    attempt = replace(ATTEMPT, **change)
    verdict = qualify_neon_attempt(pinned, ATTEMPT.agent_id, attempt)
    assert (verdict.provider, verdict.platform_attributed, verdict.model_attributed, verdict.profile_attributed) == (
        GEMINI, platform, model, model,
    )

    report = dict(kind="browser", expected=[], observed=[], instrumentation=dict.fromkeys(REQUIRED_BROWSER_SIGNALS, MEASURED))
    observations = SimpleNamespace(complete=True, browser=(report,), data=())
    arm = _gemini_arm(tmp_path, collector=lambda runner, agent: SimpleNamespace(observations=observations, attempt=attempt))
    pair = _neon(local, arm)
    monkeypatch.setattr(arm.runner, "status", lambda agent: "ended")
    pair._started[GEMINI] = SimpleNamespace(agent_id=ATTEMPT.agent_id, launched_at=0, terminal=None)
    assert pair.observe(GEMINI, ATTEMPT.agent_id).state == ("returned" if model else "bad_evidence")
    assert pair.verdicts[GEMINI] == verdict


class _FakeTransport:
    pass


def _ready_result(runner, lane):
    return {
        "check": "gemini-stop", "schema_version": stop_check.SCHEMA_VERSION, "status": "ready", "reason": None,
        "cases": dict.fromkeys(stop_check.CASES, "pass"), "descendants": dict.fromkeys(stop_check.CASES, "none"),
        "profile": gemini_trial.stop_profile(build_invocation(runner.workspace, lane)),
        "runtime": gemini_trial.stop_runtime(), "isolation": dict(stop_check.ISOLATION),
        "unobservable": list(stop_check.UNOBSERVABLE),
    }


def _with(**fields):
    return lambda proof: {**proof, "result": {**proof["result"], **fields}}


def _nested(section, **fields):
    return lambda proof: _with(**{section: {**proof["result"][section], **fields}})(proof)


def _result(edit):
    return lambda proof: {**proof, "result": edit(proof["result"])}


def _drop_result_key(key):
    return _result(lambda result: {k: v for k, v in result.items() if k != key})


def _no_app_profile(runner, lane):
    return gemini_trial.stop_profile(build_invocation(replace(runner.workspace, origin=None), lane))


def _at(now):
    return lambda proof: (proof, now)


DELAYED_CASES = {"lifecycle": "pass", "group-stop": "shutdown-unknown", "replay": "shutdown-unknown"}
DELAYED_DESCENDANTS = {"lifecycle": "none", "group-stop": "exited-unreaped", "replay": "exited-unreaped"}
NOW = 10_000.0
STOP_MATRIX = [
    ("control", lambda proof: proof, None, None),
    ("result-none", _result(lambda result: None), "missing", "missing"),
    ("result-list", _result(lambda result: list(result)), "missing", "missing"),
    ("result-empty", _result(lambda result: {}), "missing", "missing"),
    ("result-mapping-proxy", _result(MappingProxyType), "missing", "missing"),
    ("result-extra-key", _with(extra=1), "missing", "missing"),
    *((f"drop-{key}", _drop_result_key(key), "missing", "missing") for key in (
        "check", "schema_version", "status", "reason", "cases", "descendants", "profile", "runtime", "isolation",
        "unobservable",
    )),
    ("wrong-check", _with(check="cursor-stop"), "missing", "missing"),
    ("old-schema", _with(schema_version=1), "stale", "stale"),
    ("float-schema", _with(schema_version=2.0), "stale", "stale"),
    ("bool-schema", _with(schema_version=True), "stale", "stale"),
    ("str-schema", _with(schema_version="2"), "stale", "stale"),
    ("runtime-digest", _nested("runtime", digest="sha256:" + "0" * 64), "stale", "mismatch"),
    ("runtime-kernel", _nested("runtime", kernel="0.0.0"), "stale", "mismatch"),
    ("runtime-float", _nested("runtime", python=3.12), "stale", "mismatch"),
    ("status-refused", _with(status="refused"), "refused", "refused"),
    ("reason-set", _with(reason="shutdown-unknown"), "refused", "refused"),
    *((f"{case}-{outcome}", _nested("cases", **{case: outcome}), "refused", "refused")
      for case in stop_check.CASES for outcome in ("shutdown-unknown", "not-run")),
    ("isolation-unproven", _nested("isolation", network="unproven"), "refused", "refused"),
    ("unobservable-dropped", _with(unobservable=list(stop_check.UNOBSERVABLE[:-1])), "refused", "refused"),
    ("descendants-none", _with(descendants=None), "refused", "refused"),
    ("descendants-empty", _with(descendants={}), "refused", "refused"),
    ("descendants-extra-case", _nested("descendants", extra="none"), "refused", "refused"),
    ("descendants-missing-case", _with(descendants=dict.fromkeys(stop_check.CASES[:-1], "none")), "refused",
     "refused"),
    *((f"group-stop-{seen}", _nested("descendants", **{"group-stop": seen}), "refused", "refused")
      for seen in ("live", "exited-unreaped", "unobservable")),
    ("delayed-supervisor", _with(status="refused", reason="shutdown-unknown", cases=DELAYED_CASES,
                                 descendants=DELAYED_DESCENDANTS), "refused", "refused"),
    ("delayed-supervisor-claims-ready", _with(cases=DELAYED_CASES, descendants=DELAYED_DESCENDANTS), "refused",
     "refused"),
    ("profile-model", _nested("profile", model="gemini-4-neon-high"), "mismatch", "mismatch"),
    ("profile-provider", _nested("profile", provider="cursor-cloud"), "mismatch", "mismatch"),
    ("profile-digest", _nested("profile", digest="sha256:" + "0" * 64), "mismatch", "mismatch"),
    ("profile-transport", _nested("profile", transport="FakeTransport"), "mismatch", "mismatch"),
    ("kill-grace", _nested("profile", kill_grace_seconds=99), "mismatch", "mismatch"),
    ("kill-grace-float", _nested("profile", kill_grace_seconds=5.0), "mismatch", "mismatch"),
    ("kill-grace-bool", _nested("profile", kill_grace_seconds=True), "mismatch", "mismatch"),
    ("no-app-profile", "no-app", "mismatch", "mismatch"),
    ("envelope-none", lambda proof: None, None, "missing"),
    ("envelope-empty", lambda proof: {}, None, "missing"),
    ("envelope-extra-key", lambda proof: {**proof, "extra": 1}, None, "missing"),
    ("envelope-mapping-proxy", MappingProxyType, None, "missing"),
    ("bool-time", lambda proof: {**proof, "recorded_at": True}, None, "missing"),
    ("nan-time", lambda proof: {**proof, "recorded_at": float("nan")}, None, "missing"),
    ("old", lambda proof: {**proof, "recorded_at": NOW - 3601}, None, "stale"),
    ("future", lambda proof: {**proof, "recorded_at": NOW + 3600}, None, "stale"),
    *((f"now-{now!r}", _at(now), None, "stale") for now in (float("nan"), float("inf"), True, "x", None)),
    ("fake-transport", "transport", None, "mismatch"),
    ("lane-factory", "factory", None, "mismatch"),
]


@pytest.mark.parametrize("edit,worker,code", [row[1:] for row in STOP_MATRIX], ids=[row[0] for row in STOP_MATRIX])
def test_negative_matrix_refuses_in_both_consumers(local, tmp_path, monkeypatch, edit, worker, code):
    starts = []
    monkeypatch.setattr(LocalProcessTransport, "start", lambda self, *args: starts.append(args))
    arm = _gemini_arm(tmp_path)
    runner = arm.runner
    lane = lane_for(arm.bound, lane_id="lane", brief="brief", repo="acme/app", base_ref=TARGET.revision,
                    environment_name=GEMINI_ENV)
    invocation = build_invocation(runner.workspace, lane)
    proof, now = {"recorded_at": NOW - 60, "result": _ready_result(runner, lane)}, NOW
    assert teardown_refusals(proof, now=now, runner=runner, lane=lane) == ()
    assert qa_hosted_pair.stop_profile is gemini_trial.stop_profile
    if edit == "no-app":
        proof["result"]["profile"] = _no_app_profile(runner, lane)
    elif edit == "transport":
        runner.transport = _FakeTransport()
    elif edit == "factory":
        workspace = runner.workspace
        runner.workspace = lambda lane: workspace
    else:
        proof = edit(proof)
        if type(proof) is tuple:
            proof, now = proof
    if worker is not None or code is None:
        expected = None if worker is None else f"teardown-proof-{worker}"
        assert gemini_trial.teardown_refusal(proof["result"], invocation) == expected
    assert teardown_refusals(proof, now=now, runner=runner, lane=lane) == (() if code is None else (
        f"teardown-proof-{code}",))
    if code is None:
        return

    pair = _neon(local, arm, teardown=proof, clock=lambda: now)
    with pytest.raises(ValueError, match=f"^teardown-proof-{code}$" if edit != "factory" else "binding-mismatch:"):
        pair.launch(GEMINI, COST, local.payload)
    assert starts == [] and not list((tmp_path / "attempts").iterdir())


def test_ready_teardown_proof_reaches_gemini_runner(local, tmp_path, monkeypatch):
    calls = []
    arm = _gemini_arm(tmp_path)
    monkeypatch.setattr(arm.runner, "launch", lambda lane: calls.append(lane) or SimpleNamespace(
        agent_id="gemini-trial-a", adopted=False))
    lane = lane_for(arm.bound, lane_id="lane", brief="brief", repo="acme/app", base_ref=TARGET.revision,
                    environment_name=GEMINI_ENV)
    proof = {"recorded_at": NOW - 60, "result": _ready_result(arm.runner, lane)}
    pair = _neon(local, arm, teardown=proof, clock=lambda: NOW)
    assert pair.launch(GEMINI, COST, local.payload) == "gemini-trial-a"
    [sent] = calls
    assert sent.model == NEON_LOW and sent.environment_name == GEMINI_ENV
    clean_readiness = _neon(local, _gemini_arm(tmp_path / "other"), READY, teardown=proof, clock=lambda: NOW)
    with pytest.raises(ValueError, match="^binding-mismatch:target$"):
        clean_readiness.launch(GEMINI, COST, local.payload)


def test_gemini_arm_must_run_the_frozen_target_revision(local, tmp_path, monkeypatch):
    starts = []
    monkeypatch.setattr(LocalProcessTransport, "start", lambda self, *args: starts.append(args))
    arm = _gemini_arm(tmp_path / "rev")
    arm.runner.workspace = replace(arm.runner.workspace, revision="0" * 40)
    with pytest.raises(ValueError, match="^binding-mismatch:target$"):
        _neon(local, arm).launch(GEMINI, COST, local.payload)

    arm = _gemini_arm(tmp_path / "mutated")
    pair = _neon(local, arm)
    workspace = arm.runner.workspace
    for change in ({"client": tmp_path / "evil"}, {"checkout": tmp_path / "other"}, {"revision": "0" * 40},
                   {"browser": tmp_path / "evil"}, {"origin": "http://127.0.0.1:9999/"}):
        arm.runner.workspace = replace(workspace, **change)
        pair._remaining.add(GEMINI)
        with pytest.raises(ValueError, match="^binding-mismatch:arm$"):
            pair.launch(GEMINI, COST, local.payload)
    assert not starts
    assert not [*(tmp_path / "rev" / "attempts").iterdir(), *(tmp_path / "mutated" / "attempts").iterdir()]


def test_unregistered_pair_or_readiness_providers_refuse(local, tmp_path, monkeypatch):
    now = lambda: 1000  # noqa: E731
    for pair, readers in ((TrialPair("empty", ()), {}),
                          (TrialPair("unk", ("unk",)), {"unk": lambda: (FRESH, LIVE)}),
                          (TrialPair(NEON_PAIR.pair_id, (CLAUDE, CURSOR)), READERS),
                          (SimpleNamespace(pair_id=CLEAN_PAIR.pair_id, providers=CLEAN_PAIR.providers), READERS)):
        assert LiveMeter(readers, pair=pair, clock=now).observe() == MeterObservation(False, False)
        with pytest.raises(ValueError, match="^pair-unknown$"):
            HostedPairArms(local.arms, target=TARGET, readiness=READY, repo="acme/app", pair=pair)
    assert LiveMeter(NEON_READERS, pair=NEON_PAIR, clock=now).observe() == MeterObservation(True, True)

    calls = []
    arm = _gemini_arm(tmp_path)
    monkeypatch.setattr(arm.runner, "launch", lambda lane: calls.append(lane) or SimpleNamespace(
        agent_id="gemini-trial-a", adopted=False))
    lane = lane_for(arm.bound, lane_id="lane", brief="brief", repo="acme/app", base_ref=TARGET.revision,
                    environment_name=GEMINI_ENV)
    proof = {"recorded_at": NOW - 60, "result": _ready_result(arm.runner, lane)}
    for providers in (READY.providers, (CLAUDE,), (GEMINI, CLAUDE)):
        wrong = _neon(local, arm, replace(NEON_READY, providers=providers), teardown=proof, clock=lambda: NOW)
        with pytest.raises(ValueError, match="^binding-mismatch:target$"):
            wrong.launch(GEMINI, COST, local.payload)
    assert not calls
    assert _neon(local, arm, teardown=proof, clock=lambda: NOW).launch(GEMINI, COST, local.payload) == "gemini-trial-a"


@pytest.fixture
def neon_evidence(tmp_path, trial_evidence):
    receipts = {}
    for provider in NEON_PAIR.providers:
        arm = asdict(live_receipt(provider))
        for name in ("workspace_root", "datastore_root", "evidence_root"):
            arm["paths"][name] = str(tmp_path / provider / name)
        receipts[provider] = arm
    target = trial_evidence["target"]
    pair = {**target, "pair": NEON_PAIR.pair_id}
    proof = _neon_proof(_gemini_arm(tmp_path).runner)
    return json.loads(json.dumps({
        "receipts": receipts,
        "target": target,
        "opt_in": {**pair, "enabled": True},
        "approval": {**pair, "approved": True, "provider_caps": {CLAUDE: 1, GEMINI: 1}, "total_cap": 2},
        "meter": {"available": True, "trustworthy": True},
        "stop_capability": {"pair": NEON_PAIR.pair_id, "confirmed_providers": list(NEON_PAIR.providers)},
        "teardown": proof,
    }))


def _unpair(name):
    def edit(evidence):
        del evidence[name]["pair"]
    return edit


NEON_REFUSALS = [
    *((f"drop-{name}", _drop(name), "unknown", name.replace("_", "-"))
      for name in ("target", "opt_in", "approval", "meter", "stop_capability", "teardown")),
    *((f"drop-{p}", _drop("receipts", p), "unknown", f"receipt:{p}") for p in NEON_PAIR.providers),
    *((f"original-{name}", _unpair(name), "reason", f"evidence-invalid:{name}")
      for name in ("opt_in", "approval", "stop_capability")),
    *((f"clean-pair-{name}", _set(name, "pair", value=CLEAN_PAIR.pair_id), "reason", f"{code}-pair-mismatch")
      for name, code in (("opt_in", "opt-in"), ("approval", "approval"), ("stop_capability", "stop-capability"))),
    ("stop-capability-target", lambda evidence: evidence["stop_capability"].update(evidence["target"]), "reason",
     "evidence-invalid:stop_capability"),
    ("opt-in-revision", _set("opt_in", "revision", value="0" * 40), "reason", "opt-in-target-mismatch"),
    ("approval-revision", _set("approval", "revision", value="0" * 40), "reason", "approval-target-mismatch"),
    ("receipt-revision", _set("target", "revision", value="0" * 40), "reason", "receipt-revision-mismatch"),
    ("digest", _edits(*(_set(name, "manifest_digest", value="e" * 64) for name in ("target", "opt_in", "approval"))),
     "reason", "manifest-digest-not-frozen"),
    ("cursor-caps", _set("approval", "provider_caps", value={CLAUDE: 1, CURSOR: 1}), "reason",
     "provider-caps-mismatch"),
    ("total-cap", _set("approval", "total_cap", value=1), "reason", "total-cap-exceeded"),
    ("stop-unconfirmed", _set("stop_capability", "confirmed_providers", value=[CLAUDE]), "reason",
     "stop-capability-unconfirmed"),
    ("opt-in-disabled", _set("opt_in", "enabled", value=False), "reason", "opt-in-disabled"),
    ("cursor-receipt", _set("receipts", CURSOR, value={}), "reason", "evidence-invalid:receipts"),
    ("extra-key", _set("extra", value=1), "reason", "evidence-invalid:evidence"),
    ("gemini-unqualified", _set("receipts", GEMINI, "service_ready", value=False), "reason",
     "readiness-not-qualified"),
    ("teardown-malformed", _set("teardown", value={}), "reason", "teardown-proof-missing"),
    ("teardown-refused", _set("teardown", "result", "status", value="refused"), "reason", "teardown-proof-refused"),
    ("teardown-stale", _set("teardown", "recorded_at", value=FIXTURE_NOW - 3601), "reason", "teardown-proof-stale"),
]


@pytest.mark.parametrize("edit,kind,code", [c[1:] for c in NEON_REFUSALS], ids=[c[0] for c in NEON_REFUSALS])
def test_neon_assessment_refuses_unknown_or_foreign_authority(neon_evidence, trial_env, edit, kind, code):
    clean = assess_neon_pair(neon_evidence, now=FIXTURE_NOW, env=trial_env)
    assert (clean.decision, clean.reasons, clean.input_unknowns) == ("go", (), ())
    assert clean.readiness["pair"] == NEON_PAIR.pair_id
    edit(neon_evidence)
    result = assess_neon_pair(neon_evidence, now=FIXTURE_NOW, env=trial_env)
    assert (result.decision, result.launch_authority) == ("no-go", "none")
    assert code in (result.input_unknowns if kind == "unknown" else result.reasons)
    if kind == "unknown":
        assert result.input_unknowns == (code,)


@pytest.mark.parametrize("empty", [None, {}])
def test_neon_assessment_without_evidence_lists_every_input(trial_env, empty):
    result = assess_neon_pair(empty, now=FIXTURE_NOW, env=trial_env)
    assert (result.decision, result.launch_authority) == ("no-go", "none")
    assert result.input_unknowns == NEON_INPUT_UNKNOWNS == (
        "evidence", "receipt:claude-cloud", "receipt:gemini-trial", "target", "opt-in", "approval", "meter",
        "stop-capability", "teardown",
    )


def test_original_assessment_unchanged_by_neon_records(neon_evidence, trial_evidence, trial_env):
    clean = preflight.assess(trial_evidence, now=FIXTURE_NOW, env=trial_env)
    assert (clean.decision, clean.reasons, clean.input_unknowns) == ("go", (), ())
    assert INPUT_UNKNOWNS == (
        "evidence", "receipt:claude-cloud", "receipt:cursor-cloud", "target", "opt-in", "approval", "meter",
        "stop-capability",
    )
    foreign = {f"evidence-invalid:{name}" for name in ("opt_in", "approval", "stop_capability")}
    neon_under_original = preflight.assess(neon_evidence, now=FIXTURE_NOW, env=trial_env)
    assert neon_under_original.decision == "no-go"
    assert foreign <= set(neon_under_original.reasons)
    clean_under_neon = assess_neon_pair(trial_evidence, now=FIXTURE_NOW, env=trial_env)
    assert clean_under_neon.decision == "no-go"
    assert foreign <= set(clean_under_neon.reasons)


def _neon_reader(provider, source=None, **fields):
    reading = replace(FRESH, **{"observed_at": FIXTURE_NOW, **fields})
    return lambda: (reading, source or NEON_READERS[provider]()[1])


def _neon_proof(runner):
    lane = lane_for(neon_profile(GEMINI_ENV), lane_id="lane", brief="brief", repo="acme/app",
                    base_ref=TARGET.revision, environment_name=GEMINI_ENV)
    return {"recorded_at": FIXTURE_NOW - 60, "result": _ready_result(runner, lane)}


@pytest.fixture
def neon_prepare(local, tmp_path, neon_evidence, trial_evidence, trial_env, monkeypatch):
    starts, launches, events = [], [], []
    monkeypatch.setattr(LocalProcessTransport, "start", lambda self, *args: starts.append(args))
    for provider, receipt in neon_evidence["receipts"].items():
        for name in ("workspace_root", "datastore_root", "evidence_root"):
            receipt["paths"][name] = str(tmp_path / "receipts" / provider / name)
    gemini = _gemini_arm(tmp_path)
    neon_evidence["teardown"] = _neon_proof(gemini.runner)
    arms = {CLAUDE: local.arms[CLAUDE], GEMINI: gemini}
    for provider, arm in arms.items():
        monkeypatch.setattr(arm.runner, "launch", lambda lane, p=provider: launches.append(p))
    monkeypatch.setattr(arms[CLAUDE].runner, "ping", lambda: "2.1.0")
    case = SimpleNamespace(
        tmp=tmp_path, local=local, evidence=neon_evidence, clean=trial_evidence, env=trial_env, arms=arms,
        readers={p: _neon_reader(p) for p in NEON_PAIR.providers}, ledger_dir=tmp_path / "ledger",
        starts=starts, launches=launches, events=events, monkeypatch=monkeypatch,
    )

    def run(entry=prepare_neon_pair, clock=lambda: FIXTURE_NOW, **kwargs):
        for provider, arm in case.arms.items():
            ping = arm.runner.ping
            monkeypatch.setattr(arm.runner, "ping", lambda p=provider, ping=ping: events.append(("ping", p)) or ping())
        readers = {
            p: (lambda p=p, read=read: events.append(("read", p)) or read()) for p, read in case.readers.items()
        }
        return entry(case.evidence, case.arms, repo="acme/app", meter_readers=readers,
                     ledger_dir=case.ledger_dir, env=case.env, clock=clock, **kwargs)

    case.run = run
    return case


def _evidence(edit):
    return lambda case: edit(case.evidence)


def _arm_change(provider, **fields):
    return lambda case: case.arms.update({provider: replace(case.arms[provider], **fields)})


def _ledger_file(content):
    def edit(case):
        case.ledger_dir.mkdir()
        (case.ledger_dir / "trial-ledger.jsonl").write_text(content)
    return edit


def _clean_ledger(case):
    TrialLedger(case.ledger_dir).launch(good_auth(), FakeLauncher(), provider=CLAUDE, worst_case_cost=COST)
    assert (case.ledger_dir / "trial-ledger.jsonl").stat().st_size > 0


def _gemini_root(kind):
    def edit(case):
        root = case.tmp / "gemini"
        if kind == "non-empty":
            root.mkdir()
            (root / "left-over").write_text("x")
        else:
            (case.tmp / "elsewhere").mkdir()
            root.symlink_to(case.tmp / "elsewhere")
    return edit


def _mismatched_payload(case):
    real = blinded_arm_payload
    case.monkeypatch.setattr(
        sys.modules[PairRecord.__module__], "blinded_arm_payload",
        lambda receipt, **kwargs: {**real(receipt, **kwargs), "arm": receipt.provider},
    )


def _proof_edit(edit):
    return lambda case: case.evidence.update(teardown=edit(case.evidence["teardown"]))


def _no_app_profile_proof(case):
    lane = lane_for(neon_profile(GEMINI_ENV), lane_id="lane", brief="brief", repo="acme/app",
                    base_ref=TARGET.revision, environment_name=GEMINI_ENV)
    case.evidence["teardown"]["result"]["profile"] = _no_app_profile(case.arms[GEMINI].runner, lane)


def _fake_transport(case):
    case.arms[GEMINI].runner.transport = _FakeTransport()


def _shutdown_unknown(case):
    runner = case.arms[GEMINI].runner
    case.monkeypatch.setattr(runner, "_read_records", lambda directory: {
        "gemini-trial-a": SimpleNamespace(state="shutdown-unknown")})


def _raising_claude_ping(case):
    def ping():
        raise LaunchError("claude cli unavailable")
    case.monkeypatch.setattr(case.arms[CLAUDE].runner, "ping", ping)


LAUNCH_FRESH = DEFAULT_MAX_AGE_SECONDS - MAX_ARM_TIMEOUT_SECONDS - POLL_SECONDS
NEON_PREPARE_REFUSALS = [
    *((f"drop-{name}", _evidence(_drop(name)), f"input-unknown:{name.replace('_', '-')}", "static")
      for name in ("target", "opt_in", "approval", "meter", "stop_capability", "teardown")),
    *((f"drop-receipt-{p}", _evidence(_drop("receipts", p)), f"input-unknown:receipt:{p}", "static")
      for p in NEON_PAIR.providers),
    ("no-evidence", lambda case: setattr(case, "evidence", None), "input-unknown:evidence", "static"),
    ("no-gemini-arm", lambda case: case.arms.pop(GEMINI), "input-unknown:arm:gemini-trial", "static"),
    ("no-ledger-dir", lambda case: setattr(case, "ledger_dir", None), "input-unknown:ledger-dir", "static"),
    ("no-gemini-reader", lambda case: case.readers.pop(GEMINI), "input-unknown:meter-reader:gemini-trial", "static"),
    ("clean-pair-evidence", lambda case: setattr(case, "evidence", case.clean), "evidence-invalid:opt_in", "static"),
    ("foreign-approval", _evidence(_set("approval", "pair", value=CLEAN_PAIR.pair_id)), "approval-pair-mismatch",
     "static"),
    ("changed-target", _evidence(_set("target", "revision", value="0" * 40)), "opt-in-target-mismatch", "static"),
    ("cursor-arm-added", lambda case: case.arms.update({CURSOR: case.local.arms[CURSOR]}), "pair-invalid:arms",
     "static"),
    ("cursor-in-gemini-slot", lambda case: case.arms.update(
        {GEMINI: _gemini_arm(case.tmp / "cursor", runner=case.local.arms[CURSOR].runner)}), "pair-invalid:arms",
     "static"),
    ("claude-profile", lambda case: _arm_change(CLAUDE, request=replace(
        case.arms[CLAUDE].request, model="claude-not-offered"))(case), "profile-unbound:claude-cloud", "static"),
    ("ledger-used-clean", _clean_ledger, "ledger-used", "static"),
    ("ledger-used-neon", _ledger_file('{"pair":"claude-gemini-neon-clean-v1"}\n'), "ledger-used", "static"),
    ("ledger-file", lambda case: case.ledger_dir.write_text("x"), "ledger-invalid", "static"),
    ("ledger-no-parent", lambda case: setattr(case, "ledger_dir", case.tmp / "missing" / "ledger"),
     "ledger-invalid", "static"),
    ("ledger-in-receipt-root", lambda case: setattr(
        case, "ledger_dir", case.tmp / "receipts" / CLAUDE / "workspace_root" / "ledger"), "ledger-not-isolated",
     "static"),
    ("gemini-root-non-empty", _gemini_root("non-empty"), "work-root-not-fresh:gemini-trial", "static"),
    ("gemini-root-symlink", _gemini_root("symlink"), "work-root-not-fresh:gemini-trial", "static"),
    ("payload-mismatch", _mismatched_payload, "payload-mismatch", "static"),
    ("payload-unsafe", _arm_change(CLAUDE, lane_id="clean-dashboard"), "payload-unsafe", "static"),
    ("claude-environment-unbound", _arm_change(CLAUDE, environment_name="mismatched-env"),
     "binding-mismatch:environment", "static"),
    ("gemini-workspace-revision", lambda case: setattr(case.arms[GEMINI].runner, "workspace", replace(
        case.arms[GEMINI].runner.workspace, revision="0" * 40)), "binding-mismatch:target", "static"),
    ("teardown-refused", _evidence(_set("teardown", "result", "status", value="refused")),
     "teardown-proof-refused", "static"),
    ("teardown-stale", _evidence(_set("teardown", "recorded_at", value=FIXTURE_NOW - 3601)),
     "teardown-proof-stale", "static"),
    ("teardown-outlives-claude-window",
     _evidence(_set("teardown", "recorded_at", value=FIXTURE_NOW - LAUNCH_FRESH - 1)),
     "teardown-proof-stale", "static"),
    ("teardown-runtime", _proof_edit(_nested("runtime", digest="sha256:" + "0" * 64)), "teardown-proof-mismatch",
     "static"),
    ("teardown-profile", _proof_edit(_nested("profile", digest="sha256:" + "0" * 64)), "teardown-proof-mismatch",
     "static"),
    ("teardown-no-app-profile", _no_app_profile_proof, "teardown-proof-mismatch", "static"),
    ("teardown-fake-transport", _fake_transport, "teardown-proof-mismatch", "static"),
    ("meter-stale-gemini", lambda case: case.readers.update({GEMINI: _neon_reader(
        GEMINI, observed_at=FIXTURE_NOW - 301)}), "meter-not-live", "meter"),
    ("meter-cursor-in-gemini-slot", lambda case: case.readers.update({GEMINI: _neon_reader(GEMINI, LIVE)}),
     "meter-not-live", "meter"),
    ("gemini-shutdown-unknown", _shutdown_unknown, "stop-capability-unreachable:gemini-trial", "stop"),
    ("claude-ping-raises", _raising_claude_ping, "stop-capability-unreachable:claude-cloud", "stop"),
]


@pytest.mark.parametrize("edit,code,stage", [c[1:] for c in NEON_PREPARE_REFUSALS],
                         ids=[c[0] for c in NEON_PREPARE_REFUSALS])
def test_neon_prepare_refuses_before_any_call(neon_prepare, edit, code, stage):
    case = neon_prepare
    edit(case)
    ledger_existed = case.ledger_dir is not None and case.ledger_dir.exists()
    before = _snapshot(case.tmp)
    with pytest.raises(NeonRefusal) as refused:
        case.run()
    assert code in refused.value.reasons
    assert str(refused.value) == ",".join(refused.value.reasons)
    assert not case.launches and not case.starts
    assert not list((case.tmp / "attempts").iterdir())
    assert _snapshot(case.tmp) == before
    if not ledger_existed:
        assert case.ledger_dir is None or not case.ledger_dir.exists()
    pings = [event for event in case.events if event[0] == "ping"]
    if stage == "static":
        assert case.events == []
    elif stage == "meter":
        assert case.events and not pings
    else:
        assert [p for _, p in pings] == list(NEON_PAIR.providers)


def test_neon_teardown_window_edge(neon_prepare):
    case = neon_prepare
    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - LAUNCH_FRESH
    assert case.run().arms._teardown["recorded_at"] == FIXTURE_NOW - 1770

    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - MAX_ARM_TIMEOUT_SECONDS
    case.events.clear()
    with pytest.raises(NeonRefusal) as refused:
        case.run()
    assert refused.value.reasons == ("teardown-proof-stale",) and case.events == []
    assessed = assess_neon_pair(case.evidence, now=FIXTURE_NOW, env=case.env)
    assert (assessed.decision, assessed.reasons) == ("go", ())

    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - LAUNCH_FRESH - 1
    case.events.clear()
    now = [FIXTURE_NOW]
    _tracking_readers(case, now, step=1)
    _stepping_pings(case, now, 1)
    with pytest.raises(NeonRefusal) as refused:
        case.run(clock=lambda: now[0])
    assert refused.value.reasons == ("teardown-proof-stale",) and case.events == [] and now[0] == FIXTURE_NOW


def test_neon_prepare_binds_fresh_authority(neon_prepare):
    case = neon_prepare
    evidence = json.loads(json.dumps(case.evidence))
    prepared = case.run()
    target = TrialTarget(**evidence["target"])
    assert prepared.arms._target == target and prepared.arms._pair == NEON_PAIR
    assert prepared.arms._readiness.pair == NEON_PAIR.pair_id and prepared.arms._readiness.live_qualified
    assert prepared.arms._teardown == evidence["teardown"]
    auth = prepared.authorization
    for record in (auth.opt_in, auth.approval):
        assert (record.pair, record.revision, record.manifest_digest) == (
            NEON_PAIR.pair_id, target.revision, target.manifest_digest)
    assert auth.target == target and auth.opt_in.enabled and auth.approval.approved
    assert auth.stop_capability.pair == NEON_PAIR.pair_id
    assert set(auth.stop_capability.confirmed_providers) == set(NEON_PAIR.providers)
    blinded = {p: blinded_arm_payload(_load_evidence(evidence)[0][p]) for p in (CLAUDE,)}
    assert prepared.payload == blinded[CLAUDE] == case.local.payload
    assert prepared.ledger_dir == case.ledger_dir and not case.ledger_dir.exists()
    assert prepared.meter.observe().available
    assert case.events[:4] == [("read", CLAUDE), ("read", GEMINI), ("ping", CLAUDE), ("ping", GEMINI)]
    assert not case.launches and not case.starts and not list((case.tmp / "attempts").iterdir())

    case.evidence["target"]["revision"] = "0" * 40
    case.evidence["teardown"]["recorded_at"] = 0
    case.evidence["receipts"][CLAUDE]["control"]["control_id"] = "changed"
    assert prepared.arms._target == target and prepared.arms._teardown == evidence["teardown"]
    assert prepared.payload == case.local.payload


NEON_CAPS = {CLAUDE: "0.75", GEMINI: "0.5"}
BROWSER_REPORT = dict(kind="browser", expected=[], observed=[],
                      instrumentation=dict.fromkeys(REQUIRED_BROWSER_SIGNALS, MEASURED))


def _live_neon(case):
    case.evidence["approval"]["provider_caps"] = {p: float(cap) for p, cap in NEON_CAPS.items()}
    case.monkeypatch.delattr(case.arms[CLAUDE].runner, "launch")
    case.local.cli.chunks.extend([f"{_canonical(BROWSER_REPORT)}\n{_canonical(DONE)}".encode(), None])
    gemini = case.arms[GEMINI].runner
    case.monkeypatch.setattr(gemini, "launch", lambda lane: case.launches.append(GEMINI) or SimpleNamespace(
        agent_id=ATTEMPT.agent_id, adopted=False))
    case.monkeypatch.setattr(gemini, "status", lambda agent: "ended")
    observations = SimpleNamespace(complete=True, browser=(BROWSER_REPORT,), data=())
    case.arms[GEMINI] = replace(case.arms[GEMINI], collector=lambda runner, agent: SimpleNamespace(
        observations=observations, attempt=ATTEMPT))


def _launch_neon(case, stop_requested=lambda: False, **kwargs):
    operator = SimpleNamespace(stop_requested=stop_requested)
    return case.run(launch_neon_pair, operator=operator, monotonic=lambda: 0.0, sleep=lambda seconds: None, **kwargs)


def _ledger_lines(case):
    return [json.loads(line) for line in (case.ledger_dir / "trial-ledger.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("answer", [True, None, RuntimeError("private-operator")], ids=["set", "unknown", "raises"])
def test_neon_operator_stop_before_claude_launches_nothing(neon_prepare, answer):
    case = neon_prepare
    _live_neon(case)
    launch, record = _launch_neon(case, Mock(side_effect=[answer]))
    assert launch.attempted == ()
    assert not case.local.cli.launches and not case.launches and not case.starts
    assert record.stages == dict.fromkeys(NEON_PAIR.providers, ["not_launched"])
    assert record.reasons[CLAUDE] == ("operator_cancelled",)
    assert record.shutdown["stop_confirmed"] == dict.fromkeys(NEON_PAIR.providers)
    assert launch.ledger["stop_reasons"] == ["operator_cancelled"]
    snapshot = TrialLedger(case.ledger_dir, pair=NEON_PAIR).snapshot()
    assert not snapshot.reservations and snapshot.total_attempts == 0
    assert [p for kind, p in case.events if kind == "read"] == list(NEON_PAIR.providers)


@pytest.mark.parametrize("target", NEON_PAIR.providers)
def test_neon_stop_latched_during_meter_read(neon_prepare, target):
    case = neon_prepare
    _live_neon(case)
    stop = Mock(return_value=False)
    read = case.readers[GEMINI]
    probes = iter([None, *NEON_PAIR.providers])

    def meter():
        if next(probes) == target:
            stop.return_value = True
        return read()

    case.readers[GEMINI] = meter
    launch, record = _launch_neon(case, stop)
    prior = NEON_PAIR.providers[:NEON_PAIR.providers.index(target)]
    assert launch.attempted == prior
    assert not case.launches and not case.starts and len(case.local.cli.launches) == len(prior)
    assert record.stages[target] == ["not_launched"]
    assert record.reasons[target] == ("operator_cancelled",)
    snapshot = TrialLedger(case.ledger_dir, pair=NEON_PAIR).snapshot()
    assert [r.provider for r in snapshot.reservations.values()] == list(prior)
    if prior:
        assert record.stages[CLAUDE] == ["reserved", "launched", "returned"]
        assert snapshot.total_reserved == Decimal(NEON_CAPS[CLAUDE])


@pytest.mark.parametrize("confirmed", [True, False])
def test_neon_operator_stop_after_claude_launch(neon_prepare, confirmed):
    case = neon_prepare
    _live_neon(case)
    stop = Mock(return_value=False)
    runner = case.arms[CLAUDE].runner
    launch_claude = runner.launch

    def launch_then_stop(lane):
        launched = launch_claude(lane)
        stop.return_value = True
        return launched

    case.monkeypatch.setattr(runner, "launch", launch_then_stop)
    case.local.cli.stop_error = not confirmed
    launch, record = _launch_neon(case, stop)
    assert launch.attempted == (CLAUDE,)
    assert record.stages == {CLAUDE: ["reserved", "launched", "stopped"], GEMINI: ["not_launched"]}
    assert record.shutdown["stop_confirmed"][CLAUDE] is confirmed
    assert record.shutdown["escalation_required"] is not confirmed
    assert record.shutdown["unconfirmed_stop_count"] == int(not confirmed)
    assert launch.ledger["attempts"][CLAUDE] == "1/1"
    assert record.spend["reserved_worst_case"] == {CLAUDE: "0.75", GEMINI: "0", "total": "0.75"}
    assert any("-p" in call for call in case.local.cli.calls)
    assert TrialLedger(case.ledger_dir, pair=NEON_PAIR).snapshot().start_refusal == ("trial-stopped",)
    with pytest.raises(NeonRefusal, match="ledger-used"):
        _launch_neon(case)
    assert len(case.local.cli.launches) == 1 and not case.launches and not case.starts


def test_neon_pair_launch_writes_pair_tagged_record(neon_prepare):
    case = neon_prepare
    _live_neon(case)
    launch, record = _launch_neon(case)
    assert {p: d.outcome for p, d in launch.dispositions.items()} == dict.fromkeys(NEON_PAIR.providers, "returned")
    assert launch.attempted == NEON_PAIR.providers
    assert {line["pair"] for line in _ledger_lines(case)} == {NEON_PAIR.pair_id}
    snapshot = TrialLedger(case.ledger_dir, pair=NEON_PAIR).snapshot()
    assert snapshot.provider_reserved == {p: Decimal(cap) for p, cap in NEON_CAPS.items()}
    assert snapshot.total_attempts == 2
    reads = [p for kind, p in case.events if kind == "read"]
    pings = [p for kind, p in case.events if kind == "ping"]
    assert reads == list(NEON_PAIR.providers) * 3 and pings == list(NEON_PAIR.providers)
    assert len(case.local.cli.launches) == 1 and case.launches == [GEMINI]

    path = case.ledger_dir / "pair-record.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text())
    assert path.read_text() == record.render()
    assert data["pair"] == NEON_PAIR.pair_id
    assert data["assignment"]["order"] == list(NEON_PAIR.providers)
    assert data["assignment"]["lane_ids"] == dict.fromkeys(NEON_PAIR.providers, "lane")
    assert data["stages"] == dict.fromkeys(NEON_PAIR.providers, ["reserved", "launched", "returned"])
    assert data["browser_evidence"] == dict.fromkeys(NEON_PAIR.providers, "verified")
    assert data["routing_authority"] == data["launch_authority"] == "none"


LAUNCH_REFUSALS = (
    "drop-teardown", "drop-approval", "no-gemini-reader", "clean-pair-evidence", "foreign-approval", "changed-target",
    "claude-profile", "teardown-outlives-claude-window", "teardown-runtime", "meter-stale-gemini",
    "gemini-shutdown-unknown",
)


@pytest.mark.parametrize("edit,code", [c[1:3] for c in NEON_PREPARE_REFUSALS if c[0] in LAUNCH_REFUSALS],
                         ids=[c[0] for c in NEON_PREPARE_REFUSALS if c[0] in LAUNCH_REFUSALS])
def test_neon_pair_launch_refuses_before_any_call(neon_prepare, edit, code):
    case = neon_prepare
    edit(case)
    with pytest.raises(NeonRefusal) as refused:
        _launch_neon(case)
    assert code in refused.value.reasons
    assert not (case.ledger_dir / "trial-ledger.jsonl").exists()
    assert not (case.ledger_dir / "pair-record.json").exists()
    assert not case.launches and not case.starts and not case.local.cli.launches
    assert not list((case.tmp / "attempts").iterdir())


def test_neon_pair_rejects_third_launch_and_foreign_authority(neon_prepare):
    case = neon_prepare
    _live_neon(case)
    _launch_neon(case)
    ledger_bytes = (case.ledger_dir / "trial-ledger.jsonl").read_bytes()
    case.events.clear()
    with pytest.raises(NeonRefusal) as refused:
        _launch_neon(case)
    assert refused.value.reasons == ("ledger-used",) and case.events == []

    ledger = TrialLedger(case.ledger_dir, pair=NEON_PAIR)
    auth = _load_neon_evidence(case.evidence)[1]
    meter = LiveMeter(case.readers, pair=NEON_PAIR, clock=lambda: FIXTURE_NOW)
    third = {p: ledger.launch(auth, FakeLauncher(), provider=p, worst_case_cost=Decimal("0.01"), meter_probe=meter)
             for p in NEON_PAIR.providers}
    for decision in third.values():
        assert not decision.allowed
        assert {"provider-limit-reached", "total-limit-reached"} <= set(decision.reasons)
    assert len(case.local.cli.launches) == 1 and case.launches == [GEMINI]

    fresh = case.tmp / "fresh-ledger"
    case.ledger_dir = fresh
    case.evidence = case.clean
    with pytest.raises(NeonRefusal) as refused:
        _launch_neon(case)
    assert "evidence-invalid:opt_in" in refused.value.reasons and not fresh.exists()
    assert (case.tmp / "ledger" / "trial-ledger.jsonl").read_bytes() == ledger_bytes


def _tracking_readers(case, now, *, stale_gemini=False, advance_to=None, step=0):
    calls = dict.fromkeys(NEON_PAIR.providers, 0)

    def reader(provider):
        def read():
            calls[provider] += 1
            if calls[provider] == 1:
                now[0] += step
            if calls[provider] == 3 and provider == CLAUDE and advance_to is not None:
                now[0] = advance_to
            observed = now[0] - 301 if stale_gemini and provider == GEMINI and calls[provider] == 3 else now[0]
            return replace(FRESH, observed_at=observed), NEON_READERS[provider]()[1]
        return read

    case.readers = {p: reader(p) for p in NEON_PAIR.providers}


STOPS_BETWEEN_ARMS = {
    "meter-stale-after-claude": (dict(stale_gemini=True), ["not_launched"], ("preflight-not-allowed",)),
    "operator-stop-after-claude": ({}, ["not_launched"], ("operator_cancelled",)),
    "proof-stale-at-boundary": (dict(advance_to=FIXTURE_NOW + DEFAULT_MAX_AGE_SECONDS),
                                ["reserved", "failed_start"], ("launch-failed",)),
    "proof-stale-one-second-past-window": (
        dict(age=LAUNCH_FRESH - 2, step=1, advance_to=FIXTURE_NOW + 2 + MAX_ARM_TIMEOUT_SECONDS + POLL_SECONDS + 1),
        ["reserved", "failed_start"], ("launch-failed",)),
}


@pytest.mark.parametrize("variant", STOPS_BETWEEN_ARMS)
def test_neon_pair_stops_between_arms(neon_prepare, variant):
    readers, gemini_stages, gemini_reasons = STOPS_BETWEEN_ARMS[variant]
    readers = dict(readers)
    case = neon_prepare
    _live_neon(case)
    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - readers.pop("age", 60)
    now = [FIXTURE_NOW]
    _tracking_readers(case, now, **readers)
    stop = Mock(return_value=False)
    if variant == "operator-stop-after-claude":
        stop_after_return(case.monkeypatch, qa_hosted_pair, stop)
    launch, record = _launch_neon(case, stop, clock=lambda: now[0])
    if variant == "operator-stop-after-claude":
        assert [p for kind, p in case.events if kind == "read"] == list(NEON_PAIR.providers) * 2
    assert case.launches == [] and len(case.local.cli.launches) == 1
    assert list(record.stages) == list(NEON_PAIR.providers)
    assert record.stages == {CLAUDE: ["reserved", "launched", "returned"], GEMINI: gemini_stages}
    assert launch.dispositions[GEMINI].reasons == gemini_reasons
    assert json.loads((case.ledger_dir / "pair-record.json").read_text())["pair"] == NEON_PAIR.pair_id


def _stepping_pings(case, now, step):
    for arm in case.arms.values():
        ping = arm.runner.ping
        case.monkeypatch.setattr(arm.runner, "ping", lambda ping=ping: now.__setitem__(0, now[0] + step) or ping())


def _assert_no_arm_started(case):
    assert not case.ledger_dir.exists()
    assert not case.launches and not case.starts and not case.local.cli.launches
    assert not list((case.tmp / "attempts").iterdir())


@pytest.mark.parametrize("entry", ["prepare", "launch"])
@pytest.mark.parametrize("where", ["meter-reads", "pings"])
def test_neon_runway_refuses_when_validation_outlasts_window(neon_prepare, where, entry):
    case = neon_prepare
    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - LAUNCH_FRESH
    now = [FIXTURE_NOW]
    if where == "meter-reads":
        _tracking_readers(case, now, step=1)
    else:
        _stepping_pings(case, now, 1)
    with pytest.raises(NeonRefusal) as refused:
        if entry == "prepare":
            case.run(clock=lambda: now[0])
        else:
            _live_neon(case)
            _launch_neon(case, clock=lambda: now[0])
    assert refused.value.reasons == ("teardown-proof-stale",)
    assert now[0] == FIXTURE_NOW + 2
    assert case.events == [("read", CLAUDE), ("read", GEMINI), ("ping", CLAUDE), ("ping", GEMINI)]
    _assert_no_arm_started(case)


@pytest.mark.parametrize("age,step", [(LAUNCH_FRESH, 0), (LAUNCH_FRESH - 2, 1)])
def test_neon_last_launch_window(neon_prepare, age, step):
    case = neon_prepare
    _live_neon(case)
    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - age
    now = [FIXTURE_NOW]
    last_start = FIXTURE_NOW + 2 * step + MAX_ARM_TIMEOUT_SECONDS + POLL_SECONDS
    _tracking_readers(case, now, step=step, advance_to=last_start)
    launch, record = _launch_neon(case, clock=lambda: now[0])
    assert now[0] - case.evidence["teardown"]["recorded_at"] == DEFAULT_MAX_AGE_SECONDS
    assert {p: d.outcome for p, d in launch.dispositions.items()} == dict.fromkeys(NEON_PAIR.providers, "returned")
    assert record.stages == dict.fromkeys(NEON_PAIR.providers, ["reserved", "launched", "returned"])
    assert len(case.local.cli.launches) == 1 and case.launches == [GEMINI]


def test_neon_pair_refuses_delayed_first_arm(neon_prepare):
    case = neon_prepare
    _live_neon(case)
    case.evidence["teardown"]["recorded_at"] = FIXTURE_NOW - LAUNCH_FRESH
    now = [FIXTURE_NOW]
    operator = SimpleNamespace(stop_requested=lambda: False)

    def launch(delay):
        prepared = case.run(clock=lambda: now[0])
        now[0] += delay
        return _launch_prepared(prepared, operator=operator, monotonic=lambda: 0.0, sleep=lambda seconds: None)

    with pytest.raises(NeonRefusal) as refused:
        launch(1)
    assert refused.value.reasons == ("teardown-proof-stale",)
    _assert_no_arm_started(case)

    now[0] = FIXTURE_NOW
    launched, record = launch(0)
    assert {p: d.outcome for p, d in launched.dispositions.items()} == dict.fromkeys(NEON_PAIR.providers, "returned")
    assert len(case.local.cli.launches) == 1 and case.launches == [GEMINI]


def test_original_pair_unchanged_by_neon(neon_prepare, tmp_path):
    case = neon_prepare
    _live_neon(case)
    _launch_neon(case)
    neon_ledger = case.ledger_dir / "trial-ledger.jsonl"
    before = neon_ledger.read_bytes()

    clean = FakeLauncher()
    refused = TrialLedger(case.ledger_dir).launch(good_auth(), clean, provider=CLAUDE, worst_case_cost=COST)
    assert (refused.allowed, refused.reasons) == (False, ("ledger-integrity-uncertain",))
    assert "record-pair-mismatch" in TrialLedger(case.ledger_dir).snapshot().integrity_reasons
    prepared = preflight.prepare(case.clean, now=FIXTURE_NOW, env=case.env, ledger_dir=case.ledger_dir)
    stopper = SimpleNamespace(calls=[])
    stopper.launch = stopper.request_stop = stopper.confirm_stopped = lambda *args: stopper.calls.append(args)
    launch = preflight.launch_pair(
        prepared, case.clean, now=FIXTURE_NOW, env=case.env, launcher=stopper,
        operator=SimpleNamespace(stop_requested=lambda: False), ledger_dir=case.ledger_dir,
    )
    assert launch.attempted == () and not stopper.calls and not clean.calls
    assert {d.outcome for d in launch.dispositions.values()} == {"not_launched"}
    assert launch.dispositions[CLAUDE].reasons == ("ledger-integrity-uncertain",)
    assert neon_ledger.read_bytes() == before

    neon_auth = _load_neon_evidence(case.evidence)[1]
    for ledger, auth, pair in ((TrialLedger(tmp_path / "neon-fresh", pair=NEON_PAIR), good_auth(), NEON_PAIR),
                               (TrialLedger(tmp_path / "clean-fresh"), neon_auth, CLEAN_PAIR)):
        decision = ledger.launch(auth, clean, provider=CLAUDE, worst_case_cost=COST)
        assert (decision.allowed, decision.reasons) == (False, ("preflight-not-allowed",))
        assert not ledger.snapshot().reservations
        assert validate_preflight(auth, pair=pair).reasons == (
            "opt-in-pair-mismatch", "approval-pair-mismatch", "stop-capability-pair-mismatch")
    assert not clean.calls


NEON_SCENARIOS = {
    "success": ("stream", "", ("returned", ()), ("returned", ())),
    "timeout-claude": ("endless", "", ("timeout", ("timeout_exceeded",)), ("not_launched", ("pair-stopped",))),
    "timeout-gemini": ("stream", "sleep", ("returned", ()), ("timeout", ("timeout_exceeded",))),
    "collector-loss-claude": ("raises", "", ("collection_fault", ("observation-failed",)),
                              ("not_launched", ("pair-stopped",))),
    "collector-loss-gemini": ("stream", "reused-out", ("returned", ()), ("collection_fault", ("observation-failed",))),
    "budget-exhaustion-claude": ("stream", "", ("not_launched", ("preflight-not-allowed",)),
                                 ("not_launched", ("pair-stopped",))),
    "budget-exhaustion-gemini": ("stream", "", ("returned", ()), ("not_launched", ("preflight-not-allowed",))),
}
ANSWER = "expected-answer-ticket-4-defect"


@pytest.fixture
def neon_live(local, tmp_path, neon_evidence, trial_env, monkeypatch):
    for provider, receipt in neon_evidence["receipts"].items():
        for name in ("workspace_root", "datastore_root", "evidence_root"):
            receipt["paths"][name] = str(tmp_path / "receipts" / provider / name)
    neon_evidence["approval"]["provider_caps"] = {p: float(cap) for p, cap in NEON_CAPS.items()}
    monkeypatch.setattr(local.arms[CLAUDE].runner, "ping", lambda: "2.1.0")
    cleanup = []
    (tmp_path / "repo").mkdir()
    checkout, head = _make_readonly_checkout(tmp_path / "repo", cleanup)
    real = gemini_trial._checkout_immutable
    monkeypatch.setattr(gemini_trial, "_checkout_immutable", lambda c, r: r == TARGET.revision and real(c, head))
    fixture_env = {"HOME": str(tmp_path / "fixture-home")}
    handle = qa_dashboard_reset.seed(tmp_path / "fixture-lane", "dashboard", "run-1", fixture_env)
    answer_key = tmp_path / "answer-key.json"
    answer_key.write_text(json.dumps({"answer": ANSWER}) + "\n")
    out = tmp_path / "client-out"
    out.mkdir()
    case = SimpleNamespace(
        tmp=tmp_path, local=local, evidence=neon_evidence, env=trial_env, checkout=checkout, handle=handle,
        fixture_env=fixture_env, answer_key=answer_key, record=out / "record.json", launches=out / "launches",
        resets=[], plant=False, transports=[], out_dir=tmp_path / "gemini-out", ledger_dir=tmp_path / "ledger",
        monkeypatch=monkeypatch,
    )

    def reset_fixture():
        case.resets.append(1)
        qa_dashboard_reset.reset(handle, fixture_env)
        if case.plant:
            evidence_dir = tmp_path / "gemini" / "evidence"
            evidence_dir.mkdir(parents=True, exist_ok=True)
            (evidence_dir / "key.json").write_bytes(answer_key.read_bytes())

    def build(*, client_mode="", outside=()):
        obs = f"{_canonical(BROWSER_REPORT)}\n{_canonical(DONE)}\n".encode()
        client = _write_stand_in_client(out / "stand-in-agy", case.record, extra_code=(
            "import sqlite3, time\n"
            f"with open({str(case.launches)!r}, 'a') as f: f.write('x')\n"
            f"db = sqlite3.connect('file:' + {str(handle.db)!r} + '?mode=ro', uri=True)\n"
            "record['title'] = db.execute('SELECT title FROM feeder_items WHERE repo = ? AND issue = ?', "
            f"({qa_dashboard_reset._lane().REPO.lower()!r}, '4')).fetchone()[0]\n"
            "db.close()\n"
            "record['pgid'] = os.getpgid(0)\n"
            f"Path({str(case.record)!r} + '.tmp').write_text(json.dumps(record))\n"
            f"os.replace({str(case.record)!r} + '.tmp', {str(case.record)!r})\n"
            f"(Path(os.environ['QA_EVIDENCE_DIR']) / 'observations.jsonl').write_bytes({obs!r})\n"
            f"time.sleep(60 if {client_mode == 'sleep'!r} else 0)\n"
        ))
        workspace = TrialWorkspace(
            tmp_path / "gemini", checkout, TARGET.revision, client, _write_browser(out / "browser"),
            reset_fixture=reset_fixture, outside=tuple(outside), origin="http://127.0.0.1:8787/",
        )
        transport = LocalProcessTransport()
        case.transports.append(transport)
        runner = GeminiTrialRunner(workspace, transport, tmp_path / "attempts", environ=trial_env)
        if client_mode == "reused-out":
            case.out_dir.mkdir()
            (case.out_dir / "earlier.json").write_text("{}")
        collector = gemini_collector(_qa(), run_id="run-neon", lane_no=1, out_dir=case.out_dir)
        case.gemini = PairArm(runner, None, None, neon_profile(GEMINI_ENV), GEMINI_ENV, tmp_path / "gemini", "lane",
                              collector)
        case.evidence["teardown"] = _neon_proof(runner)

    def run(*, claude_reader="stream", step=1.0, readers=None):
        stream = iter([f"{_canonical(BROWSER_REPORT)}\n{_canonical(DONE)}".encode(), None])

        def read():
            if claude_reader == "raises":
                raise OSError("stream lost")
            return b"" if claude_reader == "endless" else next(stream)

        job = claude_probe_job(_qa(), "lane", "run", browser=True)
        arms = {CLAUDE: replace(local.arms[CLAUDE], collector=claude_collector(job, _qa(), lambda agent: read)),
                GEMINI: case.gemini}
        meter_readers = {p: _neon_reader(p) for p in NEON_PAIR.providers} | (readers or {})
        now = [0.0]

        def sleep(seconds):
            if case.launches.exists():
                _wait_for(case.record.exists)
            now[0] += step
            time.sleep(0.02)

        return launch_neon_pair(
            case.evidence, arms, repo="acme/app", meter_readers=meter_readers,
            ledger_dir=case.ledger_dir, env=trial_env, operator=SimpleNamespace(stop_requested=lambda: False),
            clock=lambda: FIXTURE_NOW, monotonic=lambda: now[0], sleep=sleep,
        )

    case.build, case.run = build, run
    try:
        yield case
    finally:
        for transport in case.transports:
            for _, proc in transport._procs.values():
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        for path in cleanup:
            _chmod_tree(path, writable=True)


def _exhausting_reader(provider, exhausted_on):
    calls = []

    def read():
        calls.append(1)
        used = 1 if len(calls) == exhausted_on else 0.5
        return replace(FRESH, observed_at=FIXTURE_NOW, used=used), NEON_READERS[provider]()[1]
    return read


def _dirty_ticket(case):
    with qa_fixture_db.open_readwrite(case.handle, env=case.fixture_env) as conn, conn:
        conn.execute("UPDATE feeder_items SET title = 'dirty-from-earlier-arm' WHERE issue = '4'")


@pytest.mark.parametrize("scenario", NEON_SCENARIOS)
def test_neon_pair_clean_control(neon_live, scenario):
    case = neon_live
    claude_reader, client_mode, claude_expected, gemini_expected = NEON_SCENARIOS[scenario]
    case.build(client_mode=client_mode)
    _dirty_ticket(case)
    exhausted = {"budget-exhaustion-claude": (CLAUDE, 2), "budget-exhaustion-gemini": (GEMINI, 3)}.get(scenario)
    readers = {exhausted[0]: _exhausting_reader(*exhausted)} if exhausted else {}
    step = 30.0 if scenario.startswith("timeout") else 1.0
    launch, record = case.run(claude_reader=claude_reader, step=step, readers=readers)

    expected = {CLAUDE: claude_expected, GEMINI: gemini_expected}
    assert {p: (d.outcome, d.reasons) for p, d in launch.dispositions.items()} == expected
    launched = {p for p, (outcome, _) in expected.items() if outcome not in ("not_launched", "failed_start")}
    assert record.stages == {
        p: ["reserved", "launched", outcome] if p in launched else [outcome] for p, (outcome, _) in expected.items()
    }
    gemini_started = GEMINI in launched

    lines = _ledger_lines(case)
    assert {line["pair"] for line in lines} == {NEON_PAIR.pair_id}
    assert {line["provider"] for line in lines if line["event"] in ("reserve", "launched")} == launched
    observed = {p for p, (outcome, _) in expected.items() if outcome in ("returned", "timeout")}
    assert observed <= {p for p, timing in launch.timing.items() if isinstance(timing, float)} <= launched

    payload = blinded_arm_payload(live_receipt(CLAUDE))
    assert blinded_arm_payload(live_receipt(GEMINI)) == payload
    briefs = [argv[argv.index("--cloud") + 1] for argv in case.local.cli.launches]
    assert len(briefs) == int(CLAUDE in launched)
    for brief in briefs:
        assert brief.split("\n", 1)[1] == _canonical(payload)
    client = json.loads(case.record.read_text()) if case.record.exists() else None
    assert (case.launches.read_text() if case.launches.exists() else "") == ("x" if gemini_started else "")
    assert case.resets == [1] * gemini_started
    if gemini_started:
        assert [client["stdin"]] == briefs
        assert client["title"] == qa_dashboard_reset._lane().TITLES["4"]
        assert client["home_entries"] == []
        assert Path(client["cwd"]).resolve() == case.checkout.resolve()
        with pytest.raises(ProcessLookupError):
            os.killpg(client["pgid"], 0)
        arm_id = next(line["arm_id"] for line in lines if line.get("arm_id") and line["provider"] == GEMINI)
        assert case.gemini.runner.collect_result(arm_id).state == "torn-down"
    else:
        assert client is None and not list((case.tmp / "attempts").iterdir())
    assert not (case.tmp / "gemini").exists()

    returned = {p for p, (outcome, _) in expected.items() if outcome == "returned"}
    assert {p for p, state in record.browser_evidence.items() if state == "verified"} == returned
    if GEMINI in returned:
        stream = f"{_canonical(BROWSER_REPORT)}\n{_canonical(DONE)}\n".encode()
        assert (case.out_dir / "observations.jsonl").read_bytes() == stream
    assert {p for p, served in record.served_profile.items() if served is not None} == returned
    if CLAUDE in returned:
        assert record.served_profile[CLAUDE]["platform_attributed"] is True
    if GEMINI in returned:
        assert record.served_profile[GEMINI]["model"] == NEON_LOW
        assert record.served_profile[GEMINI]["model_attributed"] is True

    stopped = any(outcome != "returned" for outcome, _ in expected.values())
    assert record.shutdown["stop_confirmed"] == {
        p: True if stopped and p in launched else None for p in NEON_PAIR.providers
    }
    assert False not in record.shutdown["terminal_confirmed"].values()
    assert record.shutdown["escalation_required"] is False
    assert record.shutdown["unconfirmed_stop_count"] == 0


@pytest.mark.parametrize("variant", ["outside", "planted"])
def test_neon_arms_never_see_peer_state_or_expected_answers(neon_live, variant):
    case = neon_live
    claude_root = case.local.arms[CLAUDE].work_root
    case.build(outside=(case.answer_key, claude_root))
    case.plant = variant == "planted"
    runner, refusals = case.gemini.runner, []

    def launch_recording_refusal(lane, launch=runner.launch):
        try:
            return launch(lane)
        except LaunchError as error:
            refusals.append(str(error))
            raise
    case.monkeypatch.setattr(runner, "launch", launch_recording_refusal)
    launch, record = case.run()
    [claude_argv] = case.local.cli.launches
    claude_brief = claude_argv[claude_argv.index("--cloud") + 1]
    gemini_ids = [line["arm_id"] for line in _ledger_lines(case) if line.get("arm_id") and line["provider"] == GEMINI]
    for leak in (ANSWER, str(case.tmp / "gemini"), NEON_LOW, GEMINI_ENV, *gemini_ids):
        assert leak not in claude_brief

    if variant == "planted":
        assert record.stages[GEMINI] == ["reserved", "failed_start"]
        assert launch.dispositions[GEMINI].reasons == ("launch-failed",)
        assert refusals == ["blinding-violation"]
        assert not case.launches.exists() and not case.record.exists()
        assert record.shutdown["stop_confirmed"] == {CLAUDE: True, GEMINI: None}
        assert record.shutdown["escalation_required"] is False
        return
    assert record.stages == dict.fromkeys(NEON_PAIR.providers, ["reserved", "launched", "returned"])
    assert refusals == []
    client = json.loads(case.record.read_text())
    seen = json.dumps([client["argv"], client["env"], client["stdin"], client["home_entries"]])
    for leak in (ANSWER, str(case.answer_key), str(claude_root), "session_trial", PINS[CLAUDE], MACHINE):
        assert leak not in seen


def _both_records(case, tmp_path, request):
    case.ledger_dir = tmp_path / "neon-ledger"
    _live_neon(case)
    _launch_neon(case)
    neon = (case.ledger_dir / "pair-record.json").read_text()
    _launch_local(tmp_path, request)
    return (tmp_path / "ledger" / "pair-record.json").read_text(), neon


def _expected_arms(text):
    data = json.loads(text)
    return {
        p: {"stages": data["stages"][p], "outcome": data["stages"][p][-1], "reasons": data["reasons"][p],
            "browser_evidence": data["browser_evidence"][p], "stop_confirmed": data["shutdown"]["stop_confirmed"][p]}
        for p in data["assignment"]["order"]
    }


def test_reconcile_both_pair_formats_offline(neon_prepare, tmp_path, request):
    clean, neon = _both_records(neon_prepare, tmp_path, request)
    AUDIT.allowed, AUDIT.events, AUDIT.active = (), [], True
    try:
        result = reconcile_pairs(clean, neon)
        out = result.render()
    finally:
        AUDIT.active = False
    assert AUDIT.events == []
    assert result.kind == "functional-smoke"
    assert result.routing_authority == result.launch_authority == "none"
    assert result.pairs == {
        CLEAN_PAIR.pair_id: {"status": "recorded", "providers": list(PROVIDERS), "arms": _expected_arms(clean),
                             "escalation_required": False},
        NEON_PAIR.pair_id: {"status": "recorded", "providers": list(NEON_PAIR.providers), "arms": _expected_arms(neon),
                            "escalation_required": False},
    }
    assert {arm["outcome"] for entry in result.pairs.values() for arm in entry["arms"].values()} == {"returned"}
    assert out == _canonical(dict(json.loads(out), pairs=result.pairs))
    assert json.loads(out)["kind"] == "functional-smoke"
    leaky = reconcile_pairs(clean.replace('"reasons":{"claude-cloud":[]', '"reasons":{"claude-cloud":["/Users/x/a"]'), neon)
    assert leaky.pairs[CLEAN_PAIR.pair_id]["arms"][CLAUDE]["reasons"] == ["/Users/x/a"]
    with pytest.raises(ValueError, match="unsafe pair reconciliation"):
        leaky.render()


NEON_FAILED_START_RECORD = _canonical(
    dict(json.loads(CLEAN_FAILED_START_RECORD.replace("cursor-cloud", GEMINI)), pair=NEON_PAIR.pair_id))


@pytest.mark.parametrize("variant", ["clean-missing", "neon-missing", "clean-invalid", "neon-swapped", "authority",
                                     "providers", "nan"])
def test_reconcile_preserves_disposition_when_one_result_missing(variant):
    clean, neon = CLEAN_FAILED_START_RECORD, NEON_FAILED_START_RECORD
    full = reconcile_pairs(clean, neon).pairs
    assert full[CLEAN_PAIR.pair_id]["arms"] == {
        CLAUDE: {"stages": ["reserved", "failed_start"], "outcome": "failed_start", "reasons": ["launch-failed"],
                 "browser_evidence": "not_observed", "stop_confirmed": None},
        CURSOR: {"stages": ["not_launched"], "outcome": "not_launched", "reasons": ["pair-stopped"],
                 "browser_evidence": "not_observed", "stop_confirmed": None},
    }
    assert full[NEON_PAIR.pair_id]["arms"][GEMINI]["outcome"] == "not_launched"
    three = json.loads(clean)
    three["stages"][GEMINI] = ["not_launched"]
    slots, present, code = {
        "clean-missing": ((None, neon), NEON_PAIR, None),
        "neon-missing": ((clean, None), CLEAN_PAIR, None),
        "clean-invalid": (("{", neon), NEON_PAIR, ["record-unparseable"]),
        "neon-swapped": ((clean, clean), CLEAN_PAIR, ["record-pair-mismatch", "record-providers-mismatch"]),
        "authority": ((clean, _canonical(dict(json.loads(neon), routing_authority="allowed"))), CLEAN_PAIR,
                      ["record-authority-invalid"]),
        "providers": ((_canonical(three), neon), NEON_PAIR, ["record-providers-mismatch"]),
        "nan": ((clean, neon.replace("null", "NaN", 1)), CLEAN_PAIR, ["record-unparseable"]),
    }[variant]
    result = reconcile_pairs(*slots)
    other = NEON_PAIR if present == CLEAN_PAIR else CLEAN_PAIR
    assert result.pairs[present.pair_id] == full[present.pair_id]
    assert result.pairs[other.pair_id] == (
        {"status": "missing"} if code is None else {"status": "invalid", "reasons": code})
    assert json.loads(result.render())["pairs"] == result.pairs


def _mappings(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _mappings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _mappings(item)


def test_reconcile_never_builds_matched_triple_or_changes_routing():
    manifest = Path(hosted.ROOT) / "tests/fixtures/qa_provider_trial/manifest.sha256"
    before = manifest.read_bytes()
    result = reconcile_pairs(CLEAN_FAILED_START_RECORD, NEON_FAILED_START_RECORD)
    data = json.loads(result.render())
    assert data == {"pairs": result.pairs, "kind": "functional-smoke", "routing_authority": "none",
                    "launch_authority": "none"}
    assert all(len(set(mapping) & {CLAUDE, CURSOR, GEMINI}) <= 2 for mapping in _mappings(data))
    assert {pair: set(entry["arms"]) for pair, entry in data["pairs"].items()} == {
        CLEAN_PAIR.pair_id: {CLAUDE, CURSOR}, NEON_PAIR.pair_id: {CLAUDE, GEMINI}}
    for name, value in (("routing_authority", "allowed"), ("launch_authority", "allowed"), ("kind", "matched")):
        with pytest.raises(ValueError, match="init=False"):
            replace(result, **{name: value})
    assert TRIAL_PROVIDERS == CLEAN_PAIR.providers == (CLAUDE, CURSOR)
    assert manifest.read_bytes() == before
