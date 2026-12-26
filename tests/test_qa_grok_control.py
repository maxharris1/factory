"""A private completed control can supply evidence, never a production opt-in."""
from dataclasses import replace
import hashlib
import io
import json
import tarfile

import pytest

from lib.qa_runners import Lane
from lib.qa_runners.grok_cli_plan import PROVIDER, ChildProfile, LaunchPlan
from lib.qa_runners.grok_control import control, environment_fingerprint, import_control, pilot
from tests.test_qa_matched_browser import write_run
from tests.test_qa_cursor_subscription import HEAD, NOW, direct_evidence, summary as summary
from tests.test_qa_grok_cli_worker import ready as ready
from tests.test_qa_grok_cli_plan import git_fixture as git_fixture


@pytest.fixture
def evidence(tmp_path, summary):
    home, grok = tmp_path / "home", tmp_path / "profile"
    home.mkdir(mode=0o700)
    grok.mkdir(mode=0o700)
    tag = control.profile_tag(ChildProfile(home, grok))
    env = environment_fingerprint("cursor-cloud", "test")
    attempt = hashlib.sha256(b"bc-proof").hexdigest()[:16]
    packet = direct_evidence(summary)
    del packet["retained"]
    packet["snapshot"].update(account=tag, options=[
        {"model": control.MODEL, "available": True, "included": None, "kind": "pin"},
    ])
    packet.update(ranking=[control.MODEL], account=tag)
    packet["cli"].update(monitor_only=True, remote_stop_attended=False,
                         verify_after_run=True, substitution_blocked=None)
    packet["send"].update(requested_model=control.MODEL, reconciled=True)
    packet["run"].update(selected=control.MODEL)
    packet["serving"].update(models=[control.MODEL])
    for section in ("run", "serving", "billing", "browser"):
        packet[section].update(account=tag, run_id=attempt)
        if section != "billing":
            packet[section].update(environment=env)
    archive = tmp_path / "control.tar"
    with tarfile.open(archive, "w") as tar:
        def add(name, data):
            item = tarfile.TarInfo(name)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
        add("summary.json", json.dumps(summary).encode())
        add("out/evaluator/manifest.json", b"{}")
        add("out/evaluator/observations.json", b"{}")
        index = 0
        for case in pilot.browser.controls.build(pilot.browser.manifest_inputs()).cases:
            for label in case.slot_order:
                for grade in pilot.browser.PLANNED[case.variant]:
                    index += 1
                    journey, size = pilot.browser.case_journey(case.journey)
                    facts = {"title:4": "Show the live run on the ticket page",
                             "title:6": "Retry the build on a fresh worker", "qa:5": "passed"}
                    seen = pilot.browser.requirement(journey, facts)
                    if grade == "seeded":
                        seen[journey.fields[-1]] = "incorrect"
                    run = tmp_path / str(index)
                    sent = write_run(run, case.case_id, size, seen, seen, journey=journey)
                    sent["verdict"] = pilot.browser.GRADES[grade]
                    (run / "submission.json").write_text(json.dumps(sent))
                    for file in run.iterdir():
                        add(f"out/evidence/{label}/{index:03d}/{file.name}", file.read_bytes())
    packet["browser"]["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    plan = LaunchPlan(
        Lane("control", control.TASK.format(head=HEAD), control.REPO, "main", "test", control.MODEL),
        "account", NOW - 100, environment_fingerprint(PROVIDER, "test"), str(tmp_path), packet["checkout"]["branch"], HEAD, "c" * 40,
        (("HOME", str(home)), ("GROK_HOME", str(grok))),
    )
    record = dict(bcId="bc-proof", workflowId="wf", agentSessionId="session", status="FINISHED",
                  modelName=control.MODEL, isArchived=False, isKilled=False)
    return dict(plan=plan, qualification_id="test", packet=packet, get_json=json.dumps(record),
                expected_bc_id="bc-proof", archive=archive, now=NOW)


def test_import_control(evidence):
    packet = evidence["packet"]
    preflight = {k: packet[k] for k in pilot.PREFLIGHT}
    assert pilot.select(preflight, NOW).model is None
    assert pilot.audit(preflight, NOW)["pilot"] == "blocked"
    record = import_control(**evidence)
    assert record.bundle.billing.attempt_id == packet["run"]["run_id"]
    assert record.bundle.billing.account == evidence["plan"].account
    assert record.bundle.served_profile.receipts[0].model == control.MODEL
    assert record.bundle.private_collection.retained_archive_sha256 == packet["browser"]["archive_sha256"]
    assert record.bundle.unattended_cancellation is None and record.bundle.one_send_recovery is None


@pytest.mark.parametrize("section,field,value", [
    ("billing", "paid_credit_debit", 1), ("billing", "new_charges", 1), ("billing", "final", False),
    ("serving", "models", ["grok-4.7", "other"]), ("serving", "complete", False),
    ("browser", "archive_sha256", "f" * 64), ("browser", "run_id", "2" * 16),
    ("run", "environment", "e" * 16), ("run", "count", 2), ("snapshot", "topups_blocked", False),
    ("send", "reconciled", False), ("send", "auto_retry", True), ("cli", "substitution_blocked", False),
])
def test_bad_receipt_cannot_qualify(evidence, section, field, value):
    evidence["packet"][section][field] = value
    with pytest.raises(ValueError, match="^grok-control-unverified$"):
        import_control(**evidence)


@pytest.mark.parametrize("change", ["id", "model", "state", "archive", "no-files", "bad-shot", "clock", "project"])
def test_bad_source_cannot_qualify(evidence, change):
    if change == "id":
        evidence["expected_bc_id"] = "bc-other"
    if change in ("model", "state"):
        field = "modelName" if change == "model" else "status"
        evidence["get_json"] = json.dumps({**json.loads(evidence["get_json"]), field: "unknown"})
    if change in ("archive", "no-files"):
        path = evidence["archive"]
        if change == "archive":
            path.write_bytes(b"damaged")
        else:
            with tarfile.open(path) as archive:
                data = archive.extractfile("summary.json").read()
            with tarfile.open(path, "w") as archive:
                info = tarfile.TarInfo("summary.json")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        evidence["packet"]["browser"]["archive_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if change == "bad-shot":
        path = evidence["archive"]
        data = path.read_bytes()
        assert b"IHDR" in data
        path.write_bytes(data.replace(b"IHDR", b"BAD!", 1))
        evidence["packet"]["browser"]["archive_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if change == "clock":
        evidence["now"] += 3700
    if change == "project":
        plan = evidence["plan"]
        evidence["plan"] = replace(plan, lane=replace(plan.lane, repo="other/repo"))
    with pytest.raises(ValueError, match="^grok-control-unverified$"):
        import_control(**evidence)


def test_import_to_host_worker_without_sending(evidence, ready, tmp_path, monkeypatch):
    """Exercise the host reader, control authorization and real worker account binding together."""
    from types import SimpleNamespace

    from lib.qa_runners import cursor_cloud, grok_monitor
    from lib.qa_runners.grok_cli import monitor_candidates
    from lib.qa_runners.grok_cli_contract import grok_cli_2_0_25_help
    from lib.qa_runners.grok_cli_qualification import RevisionControl, help_digest
    from lib.qa_runners.pool import AccountState
    from tests.test_qa_grok_cli_qualification import Authority, _authorize

    binary = tmp_path / "offline-cli"
    log = tmp_path / "offline-commands"
    binary.write_text(
        f'#!/bin/sh\necho "$@" >> "{log}"\n'
        '[ "$*" = "whoami --format json" ] || exit 1\n'
        'echo \'{"status":"authenticated","isAuthenticated":true}\'\n'
    )
    binary.chmod(0o700)
    monkeypatch.setattr(grok_monitor, "_BINARY_SHA", hashlib.sha256(binary.read_bytes()).hexdigest())
    monkeypatch.setattr(grok_monitor, "installed", lambda: True)
    monkeypatch.setenv("ORCH_QA_GROK_CLI", "on")
    lane, opt = ready()
    opt = replace(opt, cli_version="2.0.25", help_fixtures=grok_cli_2_0_25_help(), proof_bundle=None)
    (future, scope), = monitor_candidates(
        lane, opt, NOW, lambda _: (0, b'{"status":"authenticated","isAuthenticated":true}')
    )
    plan = evidence["plan"]
    plan = replace(plan, account=future.account, env=future.env, environment_fingerprint=future.environment_fingerprint,
                   lane=replace(plan.lane, environment_name=lane.environment_name))
    packet = evidence["packet"]
    tag = control.profile_tag(opt.candidates[0].profile)
    for part in (packet, packet["snapshot"], packet["run"], packet["serving"], packet["billing"], packet["browser"]):
        part["account"] = tag
        if "environment" in part:
            part["environment"] = environment_fingerprint("cursor-cloud", lane.environment_name)
    auth = _authorize(
        SimpleNamespace(launch_plan=plan), approval_policy_id="grok-cloud-composer-v1",
        login_digest=scope.login_digest, subscription_scope_digest=scope.subscription_scope_digest,
        cli_version=opt.cli_version, help_digest=help_digest(opt.help_fixtures),
        control_attempt_id=packet["run"]["run_id"],
    )
    record = import_control(**{**evidence, "plan": plan, "qualification_id": auth.qualification_id})
    authority = Authority(auth)
    revision = RevisionControl(record, authority, auth.approval_policy_id)
    source = grok_monitor.build_source(
        opt, grok_monitor.MonitorPolicy((revision,), cleared=lambda: True),
        binary=binary, work_root=tmp_path / "worker",
    )
    runner = cursor_cloud.create_for_worker(
        lambda accounts: {account: AccountState() for account in accounts},
        personal_cli=replace(source, clock=lambda: NOW),
    )
    assert runner.transport_status(lane).state == "ready"
    authority.revoked = True
    assert runner.transport_status(lane).state == "refused"
    commands = log.read_text().splitlines()
    assert commands and set(commands) == {"whoami --format json"}

@pytest.mark.parametrize("swap", ["packet", "worker", "serving", "browser"])
def test_control_cannot_cross_environments(evidence, swap):
    packet = evidence["packet"]
    if swap == "worker":
        evidence["plan"] = replace(evidence["plan"], environment_fingerprint=environment_fingerprint(PROVIDER, "other"))
    else:
        for part in (("run", "browser", "serving") if swap == "packet" else (swap,)):
            packet[part]["environment"] = environment_fingerprint("cursor-cloud", "other")
    with pytest.raises(ValueError, match="^grok-control-unverified$"):
        import_control(**evidence)
