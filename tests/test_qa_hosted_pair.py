import json
import subprocess
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.qa_browser_evidence import sanitize_report
from lib.qa_capabilities import MEASURED, UNAVAILABLE
from lib.qa_hosted_pair import HostedPairArms, PairArm, claude_collector, cursor_collector
from lib.qa_runners import AccountTarget, LaunchError
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner, claude_probe_job
from lib.qa_runners.cursor_cloud import OBSERVATION_PREFIX, cursor_probe_job
from lib.qa_trial_limits import StopReason, TrialTarget
from lib.qa_trial_profiles import ProfileRequest, bind_profile, claude_capabilities, cursor_capabilities
from lib.qa_trial_profiles import environment_fingerprint
from lib.qa_trial_readiness import REQUIRED_BROWSER_SIGNALS, blinded_arm_payload
from scripts.qa_trial_preflight import ArmObservation, _canonical
from tests.cursor_api_fake import RECORDED_ENV_ID, CursorApiFake
from tests.test_qa_observations import _qa
from tests.test_qa_trial_profiles import CLAUDE_MODELS_REPLY, CURSOR_MODELS_REPLY, PINS, _cursor_runner
from tests.test_qa_trial_readiness import CLAUDE, CURSOR, PROVIDERS, check, live_receipt

MACHINE = "ccpool_trial"
COST = Decimal("1")
READY = check([live_receipt(p) for p in PROVIDERS], env={})
TARGET = TrialTarget(READY.revision, "e" * 64)
DONE = {"kind": "done"}
CHANGES = ("profile", "file", "lanes", "symlink", "config", "revision", "fixture_digest", "environment", "manifest")


@pytest.fixture
def local(tmp_path):
    qa = _qa()
    cli = SimpleNamespace(calls=[], launches=[], machine=MACHINE, code=0, stop_error=False, chunks=[])

    def run(argv, **kwargs):
        cli.calls.append(argv)
        if argv[1] == "init":
            Path(argv[-1]).mkdir()
        if "-p" in argv and cli.stop_error:
            return subprocess.CompletedProcess(argv, 1, "", "stop failed")
        return subprocess.CompletedProcess(argv, 0, TARGET.revision if argv[1] == "rev-parse" else "", "")

    def launch(argv, **kwargs):
        cli.launches.append(argv)
        output = dict(session_id="session_trial", url="https://claude.ai/code/session_trial", machine=cli.machine)
        return subprocess.CompletedProcess(argv, cli.code, json.dumps(output), "")

    def arm(runner, caps, env, collector):
        provider = caps.provider
        request = ProfileRequest(provider, PINS[provider], None, environment_fingerprint(provider, env))
        bound = bind_profile(request, caps, READY).profile
        return PairArm(runner, request, caps, bound, env, runner.config.work_root, "lane", collector)

    config = ClaudeCloudConfig(tmp_path / "config", tmp_path / CLAUDE, tmp_path / "cache")
    claude = ClaudeCloudRunner(config, run=run, run_pty=launch, home=tmp_path, environ={})
    job = claude_probe_job(qa, "lane", "run", browser=True)
    collector = claude_collector(job, qa, lambda agent: lambda: cli.chunks.pop(0))
    with CursorApiFake() as api:
        cursor = _cursor_runner(api, tmp_path / CURSOR)
        arms = {
            CLAUDE: arm(claude, claude_capabilities(CLAUDE_MODELS_REPLY), MACHINE, collector),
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
