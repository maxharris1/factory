"""Offline proof of control-only delivery, preserving a prior failed reservation."""
import hashlib
import json
import time

import pytest

from lib.qa_runners import LaunchFailed
from scripts import qa_composer_control as cli
from tests.test_qa_cursor_subscription import receipt_control


@pytest.fixture
def rig(tmp_path, monkeypatch):
    binary = tmp_path / "tool"
    binary.write_bytes(b"stub")
    binary.chmod(0o700)
    packet = receipt_control(int(time.time()))
    packet["head"] = cli.HEAD
    packet["checkout"].update(branch=cli.BRANCH, head=cli.HEAD, remote_head=cli.HEAD)
    old = tmp_path / ".factory-cursor-browser-once"
    old.mkdir()
    (old / "plan.json").write_text(json.dumps(packet))
    (old / "exit.json").write_text('{"local_exit": 1}')
    (old / "reply.json").write_bytes(b"")
    monkeypatch.setattr(cli, "child_env", lambda *a, **kw: ())
    monkeypatch.setattr(cli.control, "profile_tag", lambda p: packet["account"])
    monkeypatch.setattr(cli.control, "DIGEST", hashlib.sha256(b"stub").hexdigest())
    monkeypatch.setattr(cli.control, "published", lambda *a: True)
    monkeypatch.setattr(cli.composer, "installed", lambda: True)
    monkeypatch.setattr(cli.composer, "check_composer", lambda c: "composer-visible")

    def invoke(send=True):
        return cli.run(packet, binary, tmp_path, tmp_path, tmp_path, tmp_path, submit=send)

    return packet, old, invoke


@pytest.mark.parametrize("lost", [True, False])
def test_control_round_trip_preserves_prior(rig, monkeypatch, lost):
    packet, old, invoke = rig
    original = {p: p.read_bytes() for p in old.iterdir()}
    new = old.parent / ".factory-cursor-composer-once"
    sends = []

    def submit(cmd, reserve, timeout):
        assert len(cmd.argv) == 1 and cmd.stdin == cli.control.TASK.format(head=cli.HEAD).encode()
        reserve()
        assert (new / "plan.json").exists()
        sends.append(1)
        if lost:
            raise LaunchFailed("unknown")
        return "bc-fake"

    monkeypatch.setattr(cli.composer, "submit", submit)
    assert invoke(False) == "composer-visible" and not new.exists()
    assert invoke() == ("reconcile-uncertain" if lost else "reconcile-reply")
    assert invoke() == "already-reserved" and len(sends) == 1
    assert original == {p: p.read_bytes() for p in old.iterdir()}


@pytest.mark.parametrize("change", ["paid", "reply", "different", "missing", "profile", "drift"])
def test_refuse_before_send(rig, monkeypatch, change):
    packet, old, invoke = rig

    def submit(cmd, reserve, timeout):
        assert change == "drift"
        packet["snapshot"]["topups_blocked"] = False
        reserve()
        pytest.fail("should have refused")

    monkeypatch.setattr(cli.composer, "submit", submit)
    if change == "paid":
        packet["snapshot"]["paid_credits_blocked"] = False
    if change == "reply":
        (old / "reply.json").write_bytes(b"unknown")
    if change == "different":
        (old / "plan.json").write_text(json.dumps(dict(packet, account="b" * 16)))
    if change == "missing":
        (old / "exit.json").unlink()
    if change == "profile":
        monkeypatch.setattr(cli.control, "profile_tag", lambda p: None)
    assert invoke() == "pre-submit-refused"
    assert not (old.parent / ".factory-cursor-composer-once").exists()


@pytest.mark.parametrize("flag", [None, False, 1, True])
def test_cli_needs_explicit_authorization(monkeypatch, capsys, flag):
    import io

    monkeypatch.setattr(cli.sys, "argv", ["tool", "authorized-once", "/bin", "/home", "/profile"])
    packet = {"authorized_control": {
        "previous_reconciled_no_submission": True, "separate_owner_approval": flag,
        "no_active_cloud_runs": True, "included_headroom_available": True,
    }}
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(packet)))
    monkeypatch.setattr(cli.os, "umask", lambda mask: None)
    calls = []

    def fake(packet, binary, home, grok_home, root, operator, *, submit):
        assert "authorized_control" not in packet
        calls.append(submit)
        return "reconcile-reply"

    monkeypatch.setattr(cli, "run", fake)
    cli.main()
    capsys.readouterr()
    assert calls == ([True] if flag is True else [])
