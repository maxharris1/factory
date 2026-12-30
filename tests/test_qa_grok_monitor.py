"""Real local git checkout, private composer and scripted cloud CLI. No provider traffic."""

from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from lib.qa_runners import LaunchFailed, RunnerOutage, submission_uncertain
from lib.qa_runners import grok_monitor as monitor
from lib.qa_runners.grok_cli import PersonalCliSource, load_personal_transport, monitor_candidates
from lib.qa_runners.grok_cli_contract import grok_cli_2_0_25_help
from lib.qa_runners.grok_cli_qualification import ControlRecord, RevisionControl, help_digest
from lib.qa_runners.grok_cli_send import GrokCliSender
from tests.test_qa_grok_cli_plan import NOW, git_fixture as git_fixture
from tests.test_qa_grok_cli_qualification import Authority, _authorize
from tests.test_qa_grok_cli_send import _config
from tests.test_qa_grok_cli_worker import cloud_worker as cloud_worker, no_rest as no_rest, ready as ready
from tests.test_qa_grok_cli_send import fake_cli as fake_cli, work_root as work_root


@pytest.fixture
def rig(tmp_path, ready, monkeypatch):
    monkeypatch.setattr(monitor, "installed", lambda: True)
    lane, opt = ready()
    opt = replace(opt, cli_version="2.0.25", help_fixtures=grok_cli_2_0_25_help())
    def read(key):
        return 0, b'{"status":"authenticated","isAuthenticated":true}'
    (plan, scope), = monitor_candidates(lane, opt, NOW, read)
    control_plan = replace(plan, lane=replace(plan.lane, lane_id="control"))
    auth = _authorize(
        SimpleNamespace(launch_plan=control_plan), approval_policy_id="grok-cloud-composer-v1",
        login_digest=scope.login_digest, subscription_scope_digest=scope.subscription_scope_digest,
        cli_version=opt.cli_version, help_digest=help_digest(opt.help_fixtures),
    )
    authority = Authority(auth)
    bundle = replace(opt.proof_bundle, unattended_cancellation=None, one_send_recovery=None)
    control = RevisionControl(ControlRecord(auth.qualification_id, control_plan, bundle), authority, auth.approval_policy_id)
    policy = monitor.MonitorPolicy((control,), cleared=lambda: True)
    binary = tmp_path / "pinned-cli"
    binary.write_bytes(b"fixture")
    monkeypatch.setattr(monitor, "_BINARY_SHA", hashlib.sha256(binary.read_bytes()).hexdigest())
    sender = GrokCliSender(_config(str(binary), tmp_path / "work"))
    source = PersonalCliSource(opt, sender, read, clock=lambda: NOW, monitor=policy)

    def worker(enabled=True, source=source):
        env = {"ORCH_QA_GROK_CLI": "on"} if enabled else {}
        return load_personal_transport(env, source, bind=lambda options, status: options)

    run = dict(bcId="bc-run", workflowId="wf", agentSessionId="as", modelName="grok-4.7", status="RUNNING",
               isArchived=False, isKilled=False)
    sends = []
    def execute(cmd, config, **kwargs):
        assert cmd.argv[1:] == ("cloud", "get", "bc-run", "--format", "json")
        return json.dumps(run).encode()
    def submit(cmd, *, reserve, timeout):
        reserve()
        sends.append(cmd)
        if not state.reply:
            raise LaunchFailed("unknown")
        return "bc-run"
    monkeypatch.setattr(monitor, "submit", submit)
    state = SimpleNamespace(worker=worker, source=source, lane=lane, sends=sends, authority=authority,
                            reply=b'{"bcId":"bc-run"}', run=run)
    monkeypatch.setattr(monitor, "read_monitor_run", execute)
    return state


def test_monitor_round_trip(rig):
    runner = rig.worker()
    assert runner.transport_status(rig.lane).state == "ready"
    launched = runner.launch(rig.lane)
    cmd, = rig.sends
    assert rig.lane.brief.encode() in cmd.stdin and rig.lane.brief not in str(cmd.argv)
    assert rig.worker().recover(rig.lane).adopted
    with pytest.raises(RunnerOutage, match="draining"):
        runner.stop(launched.agent_id)
    assert "still running" in rig.worker(False).poll_monitor()
    with pytest.raises(RunnerOutage, match="busy"):
        rig.worker().launch(replace(rig.lane, lane_id="other"))
    rig.run["status"] = "FINISHED"
    assert "confirmed" in rig.worker(False).poll_monitor()
    assert runner.status(launched.agent_id) == "ended"
    with pytest.raises(RunnerOutage):
        runner.launch(rig.lane)
    assert len(rig.sends) == 1


def test_unknown_submission_holds_slot(rig):
    rig.reply = b""
    for _ in range(2):
        with pytest.raises(RunnerOutage) as caught:
            rig.worker().launch(rig.lane)
        assert submission_uncertain(caught.value)
    assert "unresolved" in rig.worker().poll_monitor()
    with pytest.raises(RunnerOutage, match="busy"):
        rig.worker().launch(replace(rig.lane, lane_id="other"))
    assert len(rig.sends) == 1


@pytest.mark.parametrize("change", [{"workflowId":"wrong"}, {"bcId":"wrong"}, {"agentSessionId":"wrong"},
                                    {"modelName":"unknown"}, {"isKilled": True}])
def test_unbound_finish_never_releases(rig, change):
    agent = rig.worker().launch(rig.lane).agent_id
    rig.run.update(status="FINISHED", **change)
    with pytest.raises(RunnerOutage):
        rig.worker().status(agent)
    with pytest.raises(RunnerOutage, match="busy"):
        rig.worker().launch(replace(rig.lane, lane_id="other"))


def test_no_control_no_send(rig):
    with pytest.raises(LaunchFailed):
        rig.worker(False).launch(rig.lane)
    with pytest.raises(LaunchFailed):
        rig.worker().launch(replace(rig.lane, model_params=(("effort","high"),)))
    rig.authority.revoked = True
    with pytest.raises(LaunchFailed):
        rig.worker().launch(rig.lane)
    assert not rig.sends


def test_worker_cancel_restart(rig, tmp_path, cloud_worker):
    from lib.qa_runners import cursor_cloud
    from lib.qa_runners.pool import AccountState
    from tests.test_qa_grok_cli_worker import _QueuedLane
    def actual():
        return cursor_cloud.create_for_worker(
            lambda accounts: {account: AccountState() for account in accounts}, personal_cli=rig.source
        )
    (tmp_path / "lab").mkdir()
    queued = _QueuedLane(tmp_path, cloud_worker, rig.lane, rig.source.opt_in)
    queued.restart(actual())
    queued.lab.tick()
    assert queued.row()[0] == "running" and actual().monitor_busy()
    queued.cancel_run()
    queued.restart(actual())
    queued.lab.tick()
    assert queued.row()[0] == "running" and actual().monitor_busy()
    rig.run["status"] = "FINISHED"
    queued.restart(actual())
    queued.lab.tick()
    assert queued.row()[0] == "cancelled" and not actual().monitor_busy()
    assert len(rig.sends) == 1


def test_spending_guards_and_checkout(rig):
    for field in ("overages_blocked", "paid_credits_blocked", "topups_blocked"):
        opt = rig.source.opt_in
        candidate, = opt.candidates
        assert field in candidate.proof
        bad = replace(candidate, proof={**candidate.proof, field: False})
        source = replace(rig.source, opt_in=replace(opt, candidates=(bad,)))
        with pytest.raises(LaunchFailed):
            rig.worker(source=source).launch(rig.lane)
    with pytest.raises(LaunchFailed):
        rig.worker().launch(replace(rig.lane, commits=("c"*40,)))
    assert not rig.sends


def test_drain_only_reconciliation(rig):
    from lib.qa_runners.grok_cli_records import AttemptBinding, TrustedProfile
    rig.reply = b""
    with pytest.raises(RunnerOutage):
        rig.worker().launch(rig.lane)
    agent = "monitor-" + hashlib.sha256(rig.lane.lane_id.encode()).hexdigest()
    profile = TrustedProfile(rig.source.opt_in.candidates[0].account, rig.lane.environment_name)
    binding = AttemptBinding(rig.lane.lane_id, "bc-run", "wf", "as", profile)
    policy = replace(rig.source.monitor, reconcile={agent: binding})
    runner = rig.worker(False, replace(rig.source, monitor=policy))
    rig.run["status"] = "FINISHED"
    assert "confirmed" in runner.poll_monitor()
    with pytest.raises(RunnerOutage):
        runner.recover(rig.lane)
    assert not runner.monitor_busy() and len(rig.sends) == 1


def test_damaged_reservation_blocks_reentry(rig):
    runner = rig.worker()
    runner.launch(rig.lane)
    receipt = runner.root / "runs.json"
    assert rig.lane.brief not in receipt.read_text()
    assert receipt.stat().st_mode & 0o077 == 0
    receipt.write_text("{")
    with pytest.raises(RunnerOutage, match="storage"):
        rig.worker()
    assert len(rig.sends) == 1


def test_two_workers_compete_for_one_reservation(rig):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    workers = [rig.worker(), rig.worker()]
    barrier = Barrier(2)
    def launch(index):
        barrier.wait(timeout=10)
        try:
            return workers[index].launch(replace(rig.lane, lane_id=f"lane-{index}"))
        except RunnerOutage:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(launch, (0, 1)))
    assert sum(r is not None for r in results) == 1
    assert len(rig.sends) == 1 and rig.worker().monitor_busy()

def test_prior_control_must_be_reconciled_even_if_no_local_run(rig):
    policy = replace(rig.source.monitor, cleared=lambda: False)
    runner = rig.worker(source=replace(rig.source, monitor=policy))
    with pytest.raises(LaunchFailed):
        runner.launch(rig.lane)
    assert not rig.sends and not runner.monitor_busy()


def test_prior_control_guard_rechecked_before_submit(rig, monkeypatch):
    ready = [True]
    policy = replace(rig.source.monitor, cleared=lambda: ready[0])
    runner = rig.worker(source=replace(rig.source, monitor=policy))
    def changed(cmd, *, reserve, timeout):
        ready[0] = False
        reserve()
        pytest.fail("cleared check did not block submission")
    monkeypatch.setattr(monitor, "submit", changed)
    with pytest.raises(LaunchFailed):
        runner.launch(rig.lane)
    assert not runner.monitor_busy()


def test_host_builder_does_not_send_or_enable_itself(rig):
    from pathlib import Path
    config = rig.source.sender.config
    source = monitor.build_source(rig.source.opt_in, rig.source.monitor, binary=Path(config.cli_binary),
                                  work_root=Path(config.work_root))
    runner = rig.worker(False, source)
    assert runner.transport_status().state == "rolled-back"
    assert not rig.sends

def test_monitor_rejects_temporary_billing_caps(rig):
    opt = rig.source.opt_in
    candidate, = opt.candidates
    candidate = replace(candidate, proof={**candidate.proof, "spend_blocked_until": NOW + 3600,
                                          "max_billable_seconds": 600})
    source = replace(rig.source, opt_in=replace(opt, candidates=(candidate,)))
    with pytest.raises(LaunchFailed):
        rig.worker(source=source).launch(rig.lane)
    assert not rig.sends


def test_approved_git_visibility_is_limited_to_exact_origin_and_branch(tmp_path, monkeypatch):
    import subprocess
    from lib.qa_runners import grok_cli_plan as planner

    root = tmp_path / "checkout"
    root.mkdir()
    config = tmp_path / "approved"
    config.touch()
    url = "https://github.com/team/repo.git"
    env = {"GIT_CONFIG_GLOBAL": str(config), "HOME": str(tmp_path)}
    monkeypatch.setattr(planner, "_git", lambda *a: url)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == str(config)
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https"
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        return subprocess.CompletedProcess(args, 0, stdout=(visible if "--get-url" in args else b"ok"))
    monkeypatch.setattr(subprocess, "run", run)
    visible = b"https://other.invalid/team/repo"
    assert planner._visible_ref(root, "team/repo", "refs/heads/qa", env) is None
    assert len(calls) == 1
    visible = url.encode()
    assert planner._visible_ref(root, "team/repo", "refs/heads/qa", env) == "ok"
    assert calls[-1][-2:] == ["origin", "refs/heads/qa"]
