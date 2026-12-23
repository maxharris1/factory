import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, replace
from http.client import HTTPConnection
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest

from lib.brief import render_qa_brief
from lib.brief.qa import _heartbeat_helper
from lib.factory_md import QaLane, load_factory_md
from lib.qa_cloud import _startup_receipt
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES
from lib.qa_lane_progress import Milestone
from lib.qa_runners.claude_cloud import check_brief
from lib.qa_storage import STARTUP_PHASES, STARTUP_RECEIPT_CAP
from scripts import qa_startup_rehearsal as rehearsal
from scripts.qa_startup_rehearsal import (
    BOOT_WAIT_SECONDS, CASES, CLOUD_RUNNERS, RISKS, ArmResult, CaseParity, FakeUploadCollector,
    ObservedReceipt, StageCheck, StartupOutcome, StartupSpec, _drive, _git_env, _Invocation, _parity_diffs,
    HEARTBEAT_CAPABILITIES, VARIANTS, HeartbeatArm, _stranger_server, anchor_facts, build_comparison_report,
    compare_case, compare_stages, heartbeat_comparison, heartbeat_wire, main, measure_heartbeat, measure_sizes,
    render_candidate_brief, run_baseline, run_candidate_startup, summarize_seconds,
)
from tests.loopback import LISTEN_FD_ENV, bound_http_server, port_of, reserved_port
from tests.procs import alive as running
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_qa_brief import bind_clone

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/qa_startup_rehearsal.py"
MISSING = "a" * 40
FULL = ("checkout-start", "checkout", "boot", "ready", "doctor-passed")


@pytest.fixture(autouse=True)
def stop_owned_boot(tmp_path):
    yield
    owner = tmp_path / "startup" / "owner"
    if owner.exists():
        try:
            os.killpg(int(owner.read_text().splitlines()[1]), signal.SIGKILL)
        except ProcessLookupError:
            pass


_UNUSED_PORT = None


@pytest.fixture(autouse=True)
def hold_unused_loopback_port():
    global _UNUSED_PORT
    with reserved_port() as sock:
        _UNUSED_PORT = port_of(sock)
        yield
        _UNUSED_PORT = None


def unused_port():
    assert _UNUSED_PORT is not None
    return _UNUSED_PORT


def answers(port):
    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5):
            return True
    except OSError:
        return False


def server_boot(sock, *, before_exec=""):
    return f"echo $$ >> count; {before_exec}exec {bound_http_server(sock)}"


def upload(url, data):
    target = urlsplit(url)
    header = b'--test\r\nContent-Disposition: form-data; name="file"; filename="receipt.json"\r\n\r\n'
    body = header + data + b"\r\n--test--\r\n"
    conn = HTTPConnection(target.hostname, target.port, timeout=5)
    try:
        conn.request("POST", target.path, body, {"Content-Type": "multipart/form-data; boundary=test"})
        return conn.getresponse().status
    finally:
        conn.close()


def test_collector_accepts_exact_receipt_and_rejects_extra_key_wrong_type_and_oversize():
    receipt = dict(schema=1, run_id="run", lane=1, attempt=1, commit=MISSING, phase="checkout", outcome="ok")
    valid = json.dumps(receipt).encode().ljust(STARTUP_RECEIPT_CAP)
    changes = [
        dict(extra=1), dict(schema=True), dict(lane=1.0), dict(attempt="1"), dict(commit="b" * 40),
        dict(run_id="other"), dict(attempt=2), dict(lane=2), dict(phase="boot"), dict(outcome="failed"),
    ]
    invalid = [valid + b" ", b"", b'{"schema":1,' + valid.strip()[1:], valid.replace(b'"lane": 1,', b"")]
    invalid.extend(json.dumps(receipt | change).encode() for change in changes)
    with FakeUploadCollector("run", 1, 1, MISSING) as collector:
        urls = collector.urls()
        assert set(urls) == set(STARTUP_PHASES)
        assert upload(urls["checkout"], valid) == 204
        for data in invalid:
            assert upload(urls["checkout"], data) == 400
        first, *rejected = collector.observed()
        assert first.accepted and first.payload == receipt and first.size == STARTUP_RECEIPT_CAP
        assert len(rejected) == len(invalid) and not any(r.accepted for r in rejected)
        for outcome in ("passed", "failed"):
            doctor = dict(receipt, phase="doctor", outcome=outcome)
            assert upload(urls[f"doctor-{outcome}"], json.dumps(doctor).encode()) == 204
        assert upload(urls["checkout"] + "-unknown", valid) == 404


def test_invalid_refusal_bytes_establish_nothing():
    row = SimpleNamespace(run_id="run", lane_no=1, attempt=1, commit=MISSING)
    receipt = dict(schema=1, run_id="run", lane=1, attempt=1, commit=MISSING, phase="boot", outcome="refused")
    valid = json.dumps(receipt).encode()
    invalid = [
        valid[:-1], b"\xff", valid.ljust(STARTUP_RECEIPT_CAP + 1), b'{"outcome":"ok",' + valid[1:],
        *(json.dumps(receipt | change).encode() for change in (
            dict(outcome="stopped"), dict(outcome=["refused"]), dict(attempt=2), dict(attempt="1"),
            dict(lane=True), dict(run_id="stale"), dict(commit="b" * 40), dict(phase="ready"), dict(extra=1),
        )),
    ]
    with FakeUploadCollector("run", 1, 1, MISSING) as collector:
        for data in invalid:
            assert _startup_receipt(data, row, "boot") is None
            assert upload(collector.urls()["boot"], data) == 400
        observed = collector.observed()
    assert len(observed) == len(invalid)
    assert all(not r.accepted and r.outcome is None for r in observed)
    refused = StartupOutcome("BLOCKED", "setup", "boot", reached=("checkout",), boot_refused=True)
    assert compare_stages(refused, observed)[1] == StageCheck("boot", "refused", "none", "unobserved")


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", path, "-c", "user.name=QA", "-c", "user.email=qa@example.test", *args], text=True,
    ).strip()


LANE_OUTPUTS = (
    "booted", "built", "checking", "child", "count", "go", "healed", "late", "launches", "leader", "once", "pid",
    "recovered", "retried", "touched", "build/output",
)


def make_repo(tmp_path):
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    for repo in (origin, clone):
        repo.mkdir()
        git(repo, "init", "-b", "main")
    git(origin, "commit", "--allow-empty", "-m", "base")
    git(clone, "remote", "add", "origin", origin.as_uri())
    git(clone, "fetch", "origin", "main")
    git(clone, "checkout", "-b", "base", "FETCH_HEAD")
    (origin / "version").write_text("target")
    (origin / ".gitignore").write_text("".join(f"/{name}\n" for name in (*LANE_OUTPUTS, "local_settings.py", "vendor", " built")))
    git(origin, "add", "version", ".gitignore")
    git(origin, "commit", "-m", "target")
    target = git(origin, "rev-parse", "HEAD")
    git(origin, "commit", "--allow-empty", "-m", "later")
    bind_clone(clone)
    return target


def budget_deadline(seconds):
    return time.time() + HANDOVER_MARGIN_MINUTES * 60 + seconds


def write_spec(tmp_path, revision, urls, **changes):
    path = tmp_path / "spec.json"
    spec = dict(clone_dir=str(tmp_path / "clone"), worktree_dir=str(tmp_path / "worktree"),
                startup_dir=str(tmp_path / "startup"), run_id="run", lane_no=1, attempt=1, receipt_urls=urls,
                deadline_epoch=2_000_000_000, commit=revision,
                lane=dict(boot="true", base_url=f"http://127.0.0.1:{unused_port()}", doctor=["true"],
                          outputs=list(LANE_OUTPUTS)))
    spec["lane"] |= changes.pop("lane", {})
    path.write_text(json.dumps(spec | changes))
    return path


def test_checkout_exact_revision_ok_and_rerun_is_idempotent(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, target, collector.urls()))
        base = git(spec.clone_dir, "rev-parse", "HEAD")
        for reused in (False, True):
            result = run_candidate_startup(spec)
            assert result.status == "READY" and result.failure_class is None and result.reused is reused
            assert result.stage == "doctor" and result.posted == FULL
            assert git(spec.worktree_dir, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").splitlines() == [target, "HEAD"]
            assert (spec.worktree_dir / "version").read_text() == "target"
            assert git(spec.clone_dir, "rev-parse", "HEAD") == base
            assert json.loads((spec.startup_dir / "checkout.json").read_bytes())["commit"] == target
        assert [r.phase for r in collector.observed() if r.accepted] == list(FULL) * 2


def unstaged(tree):
    (tree / "version").write_text("tampered")


def staged(tree):
    unstaged(tree)
    git(tree, "add", "version")


def deleted(tree):
    (tree / "version").unlink()


def extra(tree):
    (tree / "extra.py").write_text("TAMPERED = True\n")


def staged_extra(tree):
    extra(tree)
    git(tree, "add", "extra.py")


def ignored_package(tree):
    (tree / "vendor").mkdir()
    (tree / "vendor" / "__init__.py").write_text("VALUE = 'local'\n")


def empty_ignored_package(tree):
    (tree / "vendor").mkdir()


def ignored_module(tree):
    (tree / "local_settings.py").write_text("VALUE = 'local'\n")


def space_prefixed_package(tree):
    (tree / " built").mkdir()
    (tree / " built" / "local_settings.py").write_text("VALUE = 'local'\n")


def excluded_empty_package(tree):
    with open(Path(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude", "a") as f:
        f.write("/local_pkg/\n")
    (tree / "local_pkg").mkdir()


def hidden(tree):
    git(tree, "update-index", "--assume-unchanged", "version")
    unstaged(tree)


def source(tree):
    return {str(path.relative_to(tree)): path.read_bytes() for path in tree.rglob("*") if path.is_file() and path.name != ".git"}


@pytest.mark.parametrize("tamper, start", [
    *((tamper, "target") for tamper in (unstaged, staged, deleted, extra, staged_extra, hidden, ignored_package,
                                        empty_ignored_package, ignored_module, space_prefixed_package,
                                        excluded_empty_package)),
    (extra, "base"), (staged_extra, "base"),
])
def test_changed_worktree_is_blocked_untouched_and_never_booted(tmp_path, tamper, start):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, target, collector.urls(), lane=dict(boot="echo $$ >> launches")))
        if start == "target":
            assert run_candidate_startup(spec).status == "READY"
        else:
            git(spec.clone_dir, "worktree", "add", "--detach", spec.worktree_dir, "HEAD")
        head = git(spec.worktree_dir, "rev-parse", "HEAD")
        tamper(spec.worktree_dir)
        index = git(spec.worktree_dir, "ls-files", "-s", "-v")
        before, seen = source(spec.worktree_dir), len(collector.observed())
        result = run_candidate_startup(spec)
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "checkout")
        assert result.reached == () and result.posted == ("checkout-start",) and not result.reused
        assert [r.phase for r in collector.observed()[seen:]] == ["checkout-start"]
        assert not (spec.startup_dir / "checkout.json").exists()
        assert source(spec.worktree_dir) == before
        assert git(spec.worktree_dir, "rev-parse", "HEAD") == head
        assert git(spec.worktree_dir, "ls-files", "-s", "-v") == index
        assert len(lines(spec.worktree_dir / "launches")) == (start == "target")


def test_reuse_keeps_ignored_lane_outputs_and_switches_clean_revisions(tmp_path):
    target = make_repo(tmp_path)
    later = git(tmp_path / "origin", "rev-parse", "HEAD")
    boot = "echo $$ >> launches; mkdir -p built build/output; echo $$ >> built/log; touch build/output/log"
    for revision, reused in ((target, False), (target, True), (later, False), (target, False)):
        spec = StartupSpec.load(write_spec(tmp_path, revision, {}, lane=dict(boot=boot)))
        result = run_candidate_startup(spec)
        assert result.status == "READY" and result.reused is reused
        assert git(spec.worktree_dir, "rev-parse", "HEAD") == revision
    assert (spec.worktree_dir / "version").read_text() == "target"
    assert len(lines(spec.worktree_dir / "launches")) == len(lines(spec.worktree_dir / "built" / "log")) == 4


LOCAL_SETTINGS_BOOT = (
    f"{shlex.quote(sys.executable)} -B -c \"import os, sys; from pathlib import Path; sys.path.insert(0, ''); "
    "os.path.exists('local_settings.py') or Path('local_settings.py').write_text('VALUE=' + repr(Path('version').read_text())); "
    "import local_settings; open('launches', 'a').write(Path('version').read_text() + ' ' + local_settings.VALUE + '\\n')\""
)


def edit_local_settings(tree):
    (tree / "local_settings.py").write_text("VALUE = 'local'\n")


@pytest.mark.parametrize("edit, switch", [(edit_local_settings, False), (None, False), (None, True)])
def test_ignored_module_an_earlier_boot_created_blocks_reuse_and_switch(tmp_path, edit, switch):
    target = make_repo(tmp_path)
    origin = tmp_path / "origin"
    (origin / "version").write_text("next")
    git(origin, "commit", "-am", "next")
    revision = git(origin, "rev-parse", "HEAD") if switch else target
    lane = dict(boot=LOCAL_SETTINGS_BOOT)
    assert run_candidate_startup(StartupSpec.load(write_spec(tmp_path, target, {}, lane=lane))).status == "READY"
    tree = tmp_path / "worktree"
    assert lines(tree / "launches") == ["target target"]
    if edit:
        edit(tree)
    before = source(tree)
    with FakeUploadCollector("run", 1, 1, revision) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, revision, collector.urls(), lane=lane))
        result = run_candidate_startup(spec)
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "checkout")
        assert "local_settings.py" in result.detail and result.posted == ("checkout-start",) and not result.reused
        assert [r.phase for r in collector.observed() if r.accepted] == ["checkout-start"]
    assert not (spec.startup_dir / "checkout.json").exists()
    assert source(tree) == before
    assert git(tree, "rev-parse", "HEAD") == target
    assert lines(tree / "launches") == ["target target"]


@pytest.mark.parametrize("name, switch, status", [
    ("built\rlogs", False, "BLOCKED"), ("built\rlogs", True, "BLOCKED"), ("built\nlogs", False, "READY"),
])
def test_ignored_path_matches_declared_output_only_byte_for_byte(tmp_path, name, switch, status):
    target = make_repo(tmp_path)
    origin = tmp_path / "origin"
    (origin / "version").write_text("next")
    git(origin, "commit", "-am", "next")
    revision = git(origin, "rev-parse", "HEAD") if switch else target
    with open(tmp_path / "clone" / ".git" / "info" / "exclude", "a") as f:
        f.write("/built*/\n")
    lane = dict(boot="echo $$ >> launches", outputs=[*LANE_OUTPUTS, "built\nlogs"])
    assert run_candidate_startup(StartupSpec.load(write_spec(tmp_path, target, {}, lane=lane))).status == "READY"
    tree = tmp_path / "worktree"
    (tree / name).mkdir()
    (tree / name / "local_settings.py").write_text("VALUE = 'local'\n")
    before = source(tree)
    with FakeUploadCollector("run", 1, 1, revision) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, revision, collector.urls(), lane=lane))
        result = run_candidate_startup(spec)
        assert result.status == status
        if status == "READY":
            assert result.reused and [r.phase for r in collector.observed() if r.accepted] == list(FULL)
            return
        assert (result.failure_class, result.stage, result.posted) == ("setup", "checkout", ("checkout-start",))
        assert [r.phase for r in collector.observed() if r.accepted] == ["checkout-start"]
    assert not (spec.startup_dir / "checkout.json").exists()
    assert source(tree) == before
    assert git(tree, "rev-parse", "HEAD") == target
    assert len(lines(tree / "launches")) == 1


HARD_LINKED_OUTPUT_BOOT = (
    f"{shlex.quote(sys.executable)} -c \"import os, shutil; shutil.rmtree('built', ignore_errors=True); "
    "os.mkdir('built'); f = open('built/0', 'wb'); f.truncate(33554432); f.close(); "
    "[os.link('built/0', f'built/{i}') for i in range(1, 513)]\""
)


def test_hard_linked_ignored_outputs_keep_reuse_and_switch_within_one_second_budget(tmp_path):
    target = make_repo(tmp_path)
    later = git(tmp_path / "origin", "rev-parse", "HEAD")
    for revision, reused in ((target, False), (target, True), (later, False)):
        with FakeUploadCollector("run", 1, 1, revision) as collector:
            spec = boot_spec(tmp_path, collector, revision, boot=HARD_LINKED_OUTPUT_BOOT, doctor=["true"])
            start = time.monotonic()
            result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(1)))
            assert time.monotonic() - start < 1
            assert result.status == "READY" and result.reused is reused
            assert [r.phase for r in collector.observed() if r.accepted] == list(FULL)
        assert os.stat(spec.worktree_dir / "built" / "512").st_nlink == 513


def slow_ignored_scan(tmp_path, monkeypatch, seconds):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scan = tmp_path / "scan"
    (bin_dir / "git").write_text(
        f"#!/bin/sh\ncase \"$*\" in *--ignored=matching*) echo $$ > {shlex.quote(str(scan))}; exec sleep {seconds};; esac\n"
        f"exec {shlex.quote(shutil.which('git'))} \"$@\"\n"
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return scan


def assert_blocked_without_checkout_receipt(result, collector, spec, head):
    assert (result.status, result.failure_class) == ("BLOCKED", "setup")
    assert result.posted == ("checkout-start",) and not result.reused and "boot" not in result.reached
    assert [r.phase for r in collector.observed() if r.accepted] == ["checkout-start"]
    assert not (spec.startup_dir / "checkout.json").exists()
    assert git(spec.worktree_dir, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("switch", [False, True])
def test_ignored_scan_past_the_budget_blocks_setup_without_a_checkout_receipt(tmp_path, monkeypatch, switch):
    target = make_repo(tmp_path)
    revision = git(tmp_path / "origin", "rev-parse", "HEAD") if switch else target
    assert run_candidate_startup(boot_spec(tmp_path, {}, target, boot=HARD_LINKED_OUTPUT_BOOT)).status == "READY"
    scan = slow_ignored_scan(tmp_path, monkeypatch, 30)
    with FakeUploadCollector("run", 1, 1, revision) as collector:
        spec = boot_spec(tmp_path, collector, revision, boot="echo $$ >> launches")
        start = time.monotonic()
        result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(1)))
        assert time.monotonic() - start < 1.15
        assert_blocked_without_checkout_receipt(result, collector, spec, target)
    assert not running(int(scan.read_text()))
    assert not (spec.worktree_dir / "launches").exists()


def test_checkout_that_ends_at_the_cutoff_leaves_no_checkout_receipt(tmp_path, monkeypatch):
    target = make_repo(tmp_path)
    assert run_candidate_startup(boot_spec(tmp_path, {}, target)).status == "READY"
    checkout = rehearsal._checkout

    def checkout_until_cutoff(run):
        reused = checkout(run)
        time.sleep(max(0.0, rehearsal._cutoff(run.spec) - time.time()) + 0.05)
        return reused

    monkeypatch.setattr(rehearsal, "_checkout", checkout_until_cutoff)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot="echo $$ >> launches")
        result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(0.5)))
        assert_blocked_without_checkout_receipt(result, collector, spec, target)
    assert not (spec.worktree_dir / "launches").exists()


MANY_OUTPUTS = tuple(f"{i:04}.out" for i in range(8192))


def many_ignored_outputs(tmp_path):
    target = make_repo(tmp_path)
    assert run_candidate_startup(boot_spec(tmp_path, {}, target, boot=HARD_LINKED_OUTPUT_BOOT)).status == "READY"
    exclude = Path(git(tmp_path / "clone", "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
    with exclude.open("a") as f:
        f.write("/*.out\n")
    tree = tmp_path / "worktree"
    for name in MANY_OUTPUTS:
        os.link(tree / "built" / "0", tree / name)
    return target


def test_thousands_of_declared_ignored_outputs_reuse_within_one_second_budget(tmp_path):
    target = many_ignored_outputs(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, outputs=["built", *MANY_OUTPUTS], doctor=["true"])
        start = time.monotonic()
        result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(1)))
        assert time.monotonic() - start < 1
        assert result.status == "READY" and result.reused
        assert [r.phase for r in collector.observed() if r.accepted] == list(FULL)


def test_ignored_entry_classification_past_the_budget_blocks_setup_without_a_checkout_receipt(tmp_path, monkeypatch):
    target = many_ignored_outputs(tmp_path)
    classify = rehearsal._lane_output

    def slow_classify(*args):
        time.sleep(0.001)
        return classify(*args)

    monkeypatch.setattr(rehearsal, "_lane_output", slow_classify)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, outputs=["built", *MANY_OUTPUTS], boot="echo $$ >> launches")
        start = time.monotonic()
        result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(1)))
        assert time.monotonic() - start < 2
        assert_blocked_without_checkout_receipt(result, collector, spec, target)
    assert not (spec.worktree_dir / "launches").exists()


class SlowEncodedOutput(str):
    def encode(self, *args):
        time.sleep(0.001)
        return super().encode(*args)


def test_declared_output_encoding_past_the_budget_blocks_setup_without_a_checkout_receipt(tmp_path):
    target = make_repo(tmp_path)
    assert run_candidate_startup(boot_spec(tmp_path, {}, target, boot=HARD_LINKED_OUTPUT_BOOT)).status == "READY"
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot="echo $$ >> launches")
        outputs = ("built", *map(SlowEncodedOutput, MANY_OUTPUTS))
        start = time.monotonic()
        result = run_candidate_startup(replace(spec, lane_outputs=outputs, deadline_epoch=budget_deadline(1)))
        assert time.monotonic() - start < 2
        assert_blocked_without_checkout_receipt(result, collector, spec, target)
    assert not (spec.worktree_dir / "launches").exists()


@pytest.mark.parametrize("outputs",[["/built"],["built/"], ["."], [".."], ["built/../version"], [".git"], [""], "built", [1]])
def test_spec_rejects_lane_outputs_that_are_not_normalized_relative_paths(tmp_path, outputs):
    with pytest.raises(ValueError):
        StartupSpec.load(write_spec(tmp_path, MISSING, {}, lane=dict(outputs=outputs)))


@pytest.mark.parametrize("path", ["go", "built/__init__.py"])
def test_switch_that_would_overwrite_ignored_local_file_is_blocked(tmp_path, path):
    target = make_repo(tmp_path)
    origin = tmp_path / "origin"
    lane = dict(boot="echo $$ >> launches")
    assert run_candidate_startup(StartupSpec.load(write_spec(tmp_path, target, {}, lane=lane))).status == "READY"
    tree = tmp_path / "worktree"
    for root, text in ((tree, "local"), (origin, "revision")):
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text(text)
    git(origin, "add", "-f", path)
    git(origin, "commit", "-m", "track ignored path")
    revision = git(origin, "rev-parse", "HEAD")
    before = source(tree)
    result = run_candidate_startup(StartupSpec.load(write_spec(tmp_path, revision, {}, lane=lane)))
    assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "checkout")
    assert source(tree) == before
    assert git(tree, "rev-parse", "HEAD") == target


def test_checkout_missing_revision_is_blocked_setup(tmp_path):
    make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, MISSING) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, MISSING, collector.urls(), lane=dict(boot="touch booted")))
        result = run_candidate_startup(spec)
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "checkout")
        assert result.reached == () and result.posted == ("checkout-start",)
        assert [r.phase for r in collector.observed()] == ["checkout-start"]
        assert not (spec.worktree_dir / "booted").exists()


def test_cli_prints_blocked_setup_line_and_exits_1(tmp_path):
    make_repo(tmp_path)
    path = write_spec(tmp_path, MISSING, {})
    proc = subprocess.run([sys.executable, SCRIPT, "startup", "--spec", path], capture_output=True, text=True)
    assert proc.returncode == 1
    raw, line = proc.stdout.splitlines()
    result = json.loads(raw)
    assert result["status"] == "BLOCKED" and result["failure_class"] == "setup"
    assert line.startswith("BLOCKED failure_class=setup stage=checkout: ")


def test_dropped_upload_does_not_block_checkout(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target, drop=("checkout",)) as collector:
        result = run_candidate_startup(StartupSpec.load(write_spec(tmp_path, target, collector.urls())))
        assert result.status == "READY" and result.posted == tuple(p for p in FULL if p != "checkout")
        dropped = [r.phase for r in collector.observed() if r.dropped and not r.accepted]
        assert dropped == ["checkout"]


def test_checkout_updates_own_worktree_even_with_non_http_receipt_url(tmp_path):
    target = make_repo(tmp_path)
    spec = StartupSpec.load(write_spec(tmp_path, target, {"checkout": "data:text/plain,unavailable"}))
    git(spec.clone_dir, "worktree", "add", "--detach", spec.worktree_dir, "HEAD")
    result = run_candidate_startup(spec)
    assert result.status == "READY" and not result.posted
    assert git(spec.worktree_dir, "rev-parse", "HEAD") == target


def test_checkout_leaves_unrelated_repository_untouched(tmp_path):
    origin = tmp_path / "origin"
    spec = StartupSpec.load(write_spec(tmp_path, make_repo(tmp_path), {}, worktree_dir=str(origin)))
    tip = git(origin, "rev-parse", "HEAD")
    assert run_candidate_startup(spec).status == "BLOCKED"
    assert git(origin, "rev-parse", "HEAD") == tip
    assert not (spec.startup_dir / "checkout.json").exists()


@pytest.mark.parametrize("change", [
    dict(commit="--help"), dict(run_id=".."), dict(lane_no=True), dict(attempt=0),
    dict(deadline_epoch=float("inf")), dict(lane=dict(boot="true", base_url="invalid")),
    dict(receipt_urls={"unknown": "url"}), dict(receipt_urls={"checkout": None}),
])
def test_invalid_spec(tmp_path, change):
    with pytest.raises(ValueError):
        StartupSpec.load(write_spec(tmp_path, MISSING, {}, **change))


def boot_spec(tmp_path, collector_or_urls, target, *, listen_fd=None, **lane):
    urls = collector_or_urls if isinstance(collector_or_urls, dict) else collector_or_urls.urls()
    spec = StartupSpec.load(write_spec(tmp_path, target, urls, lane=lane))
    return spec if listen_fd is None else replace(spec, listen_fd=listen_fd)


def lines(path):
    return path.read_text().splitlines() if path.exists() else []


def test_long_running_boot_is_ready_and_owned(tmp_path):
    target = make_repo(tmp_path)
    with reserved_port(inheritable=True) as sock, FakeUploadCollector("run", 1, 1, target) as collector:
        port = port_of(sock)
        spec = boot_spec(tmp_path, collector, target, listen_fd=sock.fileno(), boot=server_boot(sock),
                         base_url=f"http://127.0.0.1:{port}/version")
        result = run_candidate_startup(spec)
        assert result.status == "READY" and result.reached == ("checkout", "boot", "ready", "doctor")
        assert not result.instance_reused and 0 <= result.boot_seconds < BOOT_WAIT_SECONDS
        (pid,) = map(int, lines(spec.worktree_dir / "count"))
        assert lines(spec.startup_dir / "owner") == [f"run 1 1 {target}", str(pid)]
        assert os.getpgid(pid) == pid and answers(port)
        assert [r.phase for r in collector.observed() if r.accepted] == list(FULL)


def test_finite_boot_is_ready_when_command_exits_zero(tmp_path):
    target = make_repo(tmp_path)
    spec = boot_spec(tmp_path, {}, target, boot="touch built", doctor=["test -f built"])
    result = run_candidate_startup(spec)
    assert result.status == "READY" and {"boot", "ready", "doctor"} <= set(result.reached)
    assert not result.instance_reused and 0 <= result.boot_seconds < BOOT_WAIT_SECONDS


def test_healthy_reuse_reports_zero_boot_seconds_and_one_process(tmp_path):
    target = make_repo(tmp_path)
    with reserved_port(inheritable=True) as sock, FakeUploadCollector("run", 1, 1, target) as collector:
        port = port_of(sock)
        spec = boot_spec(tmp_path, collector, target, listen_fd=sock.fileno(), boot=server_boot(sock),
                         base_url=f"http://127.0.0.1:{port}")
        assert run_candidate_startup(spec).status == "READY"
        first = len(collector.observed())
        result = run_candidate_startup(spec)
        assert result.status == "READY" and result.instance_reused and result.boot_seconds == 0.0
        assert result.reached == ("checkout", "doctor")
        (pid,) = map(int, lines(spec.worktree_dir / "count"))
        os.kill(pid, 0)
        assert lines(spec.startup_dir / "owner")[1] == str(pid)
        again = [r.phase for r in collector.observed()[first:] if r.accepted]
        assert again == ["checkout-start", "checkout", "doctor-passed"]


def test_unrelated_listener_is_refused_and_left_running(tmp_path):
    target = make_repo(tmp_path)
    stranger = ThreadingHTTPServer(("127.0.0.1", 0), SimpleHTTPRequestHandler)
    Thread(target=stranger.serve_forever, args=(0.05,), daemon=True).start()
    port = stranger.server_port
    try:
        with FakeUploadCollector("run", 1, 1, target) as collector:
            spec = boot_spec(
                tmp_path, collector, target,
                boot=f"touch booted; exec {shlex.quote(sys.executable)} -m http.server {port} --bind 127.0.0.1",
                base_url=f"http://127.0.0.1:{port}",
            )
            result = run_candidate_startup(spec)
            assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "boot")
            assert "did not start" in result.detail and result.boot_refused
            assert result.reached == ("checkout",) and result.posted == FULL[:3]
            assert not (spec.worktree_dir / "booted").exists()
            assert not (spec.startup_dir / "owner").exists()
            assert collector.observed()[-1].outcome == "refused"
            assert answers(port)
    finally:
        stranger.shutdown()
        stranger.server_close()


@pytest.mark.parametrize("recover", ["echo r >> recovered", None])
def test_failed_doctor_recovers_once_then_blocks_setup(tmp_path, recover):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot="echo b >> count", doctor=["echo sick; false"],
                         recover=recover)
        result = run_candidate_startup(spec)
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "doctor")
        assert result.recovery_attempts == 1 and "sick" in result.detail
        if recover:
            assert lines(spec.worktree_dir / "recovered") == ["r"]
            assert lines(spec.worktree_dir / "count") == ["b"]
        else:
            assert lines(spec.worktree_dir / "count") == ["b", "b"]
        accepted = [r.phase for r in collector.observed() if r.accepted]
        assert accepted.count("doctor-failed") == 1 and "doctor-passed" not in accepted


def test_doctor_passes_after_one_recovery(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, doctor=["test -f healed"],
                         recover="touch healed; echo r >> recovered")
        result = run_candidate_startup(spec)
        assert result.status == "READY" and result.recovery_attempts == 1
        assert lines(spec.worktree_dir / "recovered") == ["r"]
        assert result.posted[-2:] == ("doctor-failed", "doctor-passed")
        assert compare_stages(result, collector.observed())[-1] == StageCheck("doctor", "passed", "passed", "match")
        assert compare_stages(result, collector.observed()[:-1])[-1].verdict == "unobserved"


_FOREIGN = """\
import socket, sys, time
from pathlib import Path
go = Path(sys.argv[1])
while not go.exists():
    time.sleep(0.02)
listener = socket.socket(fileno=int(sys.argv[2]))
listener.listen(1)
conn, _ = listener.accept()
conn.recv(65536)
conn.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\nok")
Path(sys.argv[3]).touch()
conn.close()
"""

_SILENT = "import socket, sys, time; s = socket.socket(); s.bind((sys.argv[1], int(sys.argv[2]))); s.listen(); time.sleep(60)"


def test_answer_from_a_foreign_process_is_not_owned_even_when_boot_listens_on_the_port(tmp_path):
    target = make_repo(tmp_path)
    (tmp_path / "foreign.py").write_text(_FOREIGN)
    go, served = tmp_path / "go", tmp_path / "served"
    with reserved_port(inheritable=True) as sock:
        port = port_of(sock)
        foreign = subprocess.Popen(
            [sys.executable, tmp_path / "foreign.py", go, str(sock.fileno()), served],
            pass_fds=(sock.fileno(),),
        )
        try:
            spec = boot_spec(tmp_path, {}, target, base_url=f"http://127.0.0.1:{port}/", doctor=["true"],
                             boot=f"touch {go}; exec {shlex.quote(sys.executable)} -c {shlex.quote(_SILENT)} 127.0.0.2 {port}")
            result = run_candidate_startup(spec)
            foreign.wait(timeout=10)
        finally:
            foreign.kill()
        assert served.exists()
        assert (result.status, result.stage) == ("BLOCKED", "ready") and "did not start" in result.detail
        assert not (spec.startup_dir / "owner").exists()


def test_boot_answering_is_owned_while_a_stranger_listens_on_another_address(tmp_path):
    target = make_repo(tmp_path)
    with reserved_port(inheritable=True) as sock, socket.socket(socket.AF_INET6) as stranger:
        port = port_of(sock)
        try:
            stranger.bind(("::1", port))
        except OSError:
            pytest.skip("no IPv6 loopback here")
        stranger.listen()
        spec = boot_spec(tmp_path, {}, target, listen_fd=sock.fileno(), boot=server_boot(sock),
                         base_url=f"http://127.0.0.1:{port}/")
        result = run_candidate_startup(spec)
    assert result.status == "READY" and result.reached == ("checkout", "boot", "ready", "doctor"), result


_TRUNCATED = """\
import socket, sys
s = socket.socket(fileno=int(sys.argv[1]))
s.listen(8)
while True:
    c, _ = s.accept()
    c.recv(65536)
    c.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: %d\\r\\n\\r\\n" % int(sys.argv[2]) + b"x" * int(sys.argv[3]))
    c.close()
"""


@pytest.mark.parametrize("sent, ready", [(0, False), (64, True)])
def test_default_health_check_needs_the_whole_declared_body(tmp_path, sent, ready):
    target = make_repo(tmp_path)
    (tmp_path / "lane.py").write_text(_TRUNCATED)
    with reserved_port(inheritable=True) as sock:
        port, fd = port_of(sock), sock.fileno()
        boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {fd} 64 {sent}"
        spec = replace(StartupSpec.load(write_spec(tmp_path, target, {}, deadline_epoch=budget_deadline(3),
                                                   lane=dict(boot=boot, doctor=[], base_url=f"http://127.0.0.1:{port}/"))),
                       listen_fd=fd)
        result = run_candidate_startup(spec)
    assert (result.status == "READY") is ready, result
    if not ready:
        assert result.stage == "ready" and "doctor" not in result.reached


def test_recover_timeout_stops_the_whole_command_group(tmp_path):
    target = make_repo(tmp_path)
    late = "import time; from pathlib import Path; time.sleep(2.5); Path('late').touch()"
    started = time.time()
    spec = StartupSpec.load(write_spec(
        tmp_path, target, {}, deadline_epoch=budget_deadline(1.5),
        lane=dict(boot="true", doctor=["false"], recover=f"{shlex.quote(sys.executable)} -c {shlex.quote(late)}; echo done"),
    ))
    result = run_candidate_startup(spec)
    assert (result.status, result.stage, result.recovery_attempts) == ("BLOCKED", "doctor", 1)
    time.sleep(max(0.0, started + 4 - time.time()))
    assert not (spec.worktree_dir / "late").exists()


def test_cli_recovers_once_when_doctor_prints_undecodable_bytes(tmp_path):
    target = make_repo(tmp_path)
    path = write_spec(tmp_path, target, {}, lane=dict(doctor=["printf '\\377' >&2; exit 1"], recover="touch recovered"))
    proc = subprocess.run([sys.executable, SCRIPT, "startup", "--spec", path], capture_output=True, text=True)
    assert proc.returncode == 1, proc.stderr
    raw, line = proc.stdout.splitlines()
    assert json.loads(raw)["recovery_attempts"] == 1
    assert line.startswith("BLOCKED failure_class=setup stage=doctor: ")
    assert (tmp_path / "worktree" / "recovered").exists()


_CANNED = """\
import socket, sys
s = socket.socket(fileno=int(sys.argv[1]))
s.listen(8)
responses = [bytes.fromhex(h) for h in sys.argv[2:]]
for n in range(10 ** 6):
    c, _ = s.accept()
    c.recv(65536)
    c.sendall(responses[min(n, len(responses) - 1)])
    c.close()
"""


@pytest.mark.parametrize("response, ready", [
    (b"HTTP/1.1 103 Early Hints\r\nLink: </main.css>\r\n\r\n", False),
    (b"HTTP/1.1 103 Early Hints\r\nLink: </main.css>\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nxx", False),
    (b"HTTP/1.0 200 OK\r\n", False),
    (b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r", False),
    (b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n" + b"x" * 20, True),
    (b"HTTP/1.0 204 No Content\r\n\r\n", True),
    (b"HTTP/1.0 404 Not Found\r\nContent-Length: 2\r\n\r\nno", True),
    (b"HTTP/1.0 200 OK\r\n\r\nclose-delimited", True),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhe", False),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n", False),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n", False),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhello\r\n0\r\n\r\n", False),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n", True),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nA;x=1\r\n0123456789\r\n0\r\nX-T: 1\r\n\r\n", True),
])
def test_default_health_check_needs_complete_headers_and_final_response(tmp_path, response, ready):
    target = make_repo(tmp_path)
    (tmp_path / "lane.py").write_text(_CANNED)
    with reserved_port(inheritable=True) as sock, FakeUploadCollector("run", 1, 1, target) as collector:
        port, fd = port_of(sock), sock.fileno()
        boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {fd} {response.hex()}"
        spec = replace(StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(3),
                                                   lane=dict(boot=boot, doctor=[], base_url=f"http://127.0.0.1:{port}/"))),
                       listen_fd=fd)
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    assert (result.status == "READY") is ready, result
    assert ("ready" in accepted, "doctor-passed" in accepted) == (ready, ready)


_RETRIED = """\
import socket, sys, threading, time
from pathlib import Path
retried, gap = Path(sys.argv[2]), float(sys.argv[3])
s = socket.socket(fileno=int(sys.argv[1]))
s.listen(8)
def serve(c, first):
    c.recv(65536)
    if first:
        c.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\nok")
    elif not retried.exists():
        c.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\n")
    else:
        c.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: 9\\r\\n\\r\\n")
        for _ in range(9):
            time.sleep(gap)
            c.sendall(b"x")
    c.close()
first = True
while True:
    c, _ = s.accept()
    threading.Thread(target=serve, args=(c, first), daemon=True).start()
    first = False
"""


@pytest.mark.parametrize("gap, ready", [(1.0, False), (0.0, True)])
def test_default_health_recheck_is_bounded_by_the_deadline(tmp_path, gap, ready):
    target = make_repo(tmp_path)
    (tmp_path / "lane.py").write_text(_RETRIED)
    retried = tmp_path / "worktree" / "retried"
    started = time.time()
    with reserved_port(inheritable=True) as sock, FakeUploadCollector("run", 1, 1, target) as collector:
        port, fd = port_of(sock), sock.fileno()
        boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {fd} {retried} {gap}"
        spec = replace(StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(2),
                                                   lane=dict(boot=boot, doctor=[], recover="touch retried",
                                                             base_url=f"http://127.0.0.1:{port}/"))),
                       listen_fd=fd)
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    elapsed = time.time() - started
    assert retried.exists() and result.recovery_attempts == 1, result
    assert (result.status == "READY") is ready and accepted.count("doctor-failed") == 1, result
    assert ("doctor-passed" in accepted) is ready
    if not ready:
        assert result.stage == "doctor" and elapsed < 4, (elapsed, result)


def test_default_doctor_needs_a_whole_chunked_body_after_a_whole_ready_answer(tmp_path):
    target = make_repo(tmp_path)
    (tmp_path / "lane.py").write_text(_CANNED)
    whole = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    cut = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhe"
    with reserved_port(inheritable=True) as sock, FakeUploadCollector("run", 1, 1, target) as collector:
        port, fd = port_of(sock), sock.fileno()
        boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {fd} {whole.hex()} {cut.hex()}"
        spec = replace(StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(3),
                                                   lane=dict(boot=boot, doctor=[], recover="true",
                                                             base_url=f"http://127.0.0.1:{port}/"))),
                       listen_fd=fd)
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    assert (result.status, result.stage, result.recovery_attempts) == ("BLOCKED", "doctor", 1), result
    assert "ready" in accepted and "doctor-passed" not in accepted


_SLOW_DOCTOR = """\
import socket, sys, threading, time
s = socket.socket(fileno=int(sys.argv[1]))
s.listen(8)
def serve(c, delay):
    c.recv(65536)
    time.sleep(delay)
    c.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\nok")
    c.close()
for n in range(10 ** 6):
    c, _ = s.accept()
    threading.Thread(target=serve, args=(c, (0.0, 3.0)[n] if n < 2 else 0.7), daemon=True).start()
"""


@pytest.mark.parametrize("slow", ["probe", "doctor"])
def test_reuse_cutoff_preserves_owned_server(tmp_path, slow):
    target = make_repo(tmp_path)
    with reserved_port(inheritable=True) as sock:
        port, fd = port_of(sock), sock.fileno()
        if slow == "probe":
            (tmp_path / "lane.py").write_text(_SLOW_DOCTOR)
            boot = f"echo $$ >> count; exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {fd}"
        else:
            boot = server_boot(sock, before_exec="trap '' TERM; ")
        spec = boot_spec(tmp_path, {}, target, listen_fd=fd, boot=boot, base_url=f"http://127.0.0.1:{port}")
        owner = spec.startup_dir / "owner"
        try:
            assert run_candidate_startup(spec).status == "READY"
            recorded = lines(owner)
            pid = int(recorded[1])
            lane = replace(spec.lane, doctor=("touch checking; sleep 30",)) if slow == "doctor" else spec.lane
            blocked = run_candidate_startup(replace(spec, lane=lane, deadline_epoch=budget_deadline(1.5)))
            assert (blocked.status, blocked.failure_class, blocked.stage) == ("BLOCKED", "setup", "reserve")
            assert blocked.reached == ("checkout",)
            if slow == "doctor":
                assert (spec.worktree_dir / "checking").exists()
            preserved = lines(owner)
            retry = run_candidate_startup(spec)
            assert (preserved, running(pid)) == (recorded, True)
            assert retry.status == "READY" and retry.instance_reused
            assert lines(spec.worktree_dir / "count") == [str(pid)]
        finally:
            if not owner.exists():
                stop_test_groups(spec.worktree_dir)


def test_recovery_is_not_started_once_the_deadline_has_passed(tmp_path):
    target = make_repo(tmp_path)
    (tmp_path / "lane.py").write_text(_SLOW_DOCTOR)
    retried = tmp_path / "worktree" / "retried"
    started = time.time()
    with reserved_port(inheritable=True) as sock, FakeUploadCollector("run", 1, 1, target) as collector:
        port, fd = port_of(sock), sock.fileno()
        boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {fd}"
        spec = replace(StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(2),
                                                   lane=dict(boot=boot, doctor=[], recover="echo x >> retried",
                                                             base_url=f"http://127.0.0.1:{port}/"))),
                       listen_fd=fd)
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    elapsed = time.time() - started
    assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "doctor"), result
    assert not retried.exists() and "doctor-passed" not in accepted and elapsed < 2.5, (elapsed, result)


def test_stage_comparison_matches_actual_at_checkout_boot_ready_doctor(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target)
        result = run_candidate_startup(spec)
        observed = collector.observed()
    assert result.status == "READY"
    assert compare_stages(replace(result, posted=()), observed) == (
        StageCheck("checkout", "ok", "ok", "match"),
        StageCheck("boot", "ok", "ok", "match"),
        StageCheck("ready", "ok", "ok", "match"),
        StageCheck("doctor", "passed", "passed", "match"),
    )
    with FakeUploadCollector("run", 1, 1, MISSING) as collector:
        blocked = run_candidate_startup(boot_spec(tmp_path, collector, MISSING))
        assert upload(collector.urls()["ready"], b"{}") == 400
        checks = compare_stages(blocked, collector.observed())
    assert blocked.stage == "checkout"
    assert checks == tuple(StageCheck(stage, "none", "none", "match")
                           for stage in ("checkout", "boot", "ready", "doctor"))
    assert all(check.verdict == "false_success" for check in compare_stages(blocked, observed))


@pytest.mark.parametrize("actual,seen,verdict", [
    ("none", "ok", "false_success"), ("none", "refused", "false_success"),
    ("refused", "ok", "false_success"), ("refused", "none", "unobserved"),
    ("ok", "refused", "contradicted"), ("ok", "none", "unobserved"),
])
def test_stage_checks_never_match_when_observation_differs(actual, seen, verdict):
    reached = ("checkout", "boot") if actual == "ok" else ("checkout",)
    result = StartupOutcome("BLOCKED", "setup", "boot", reached=reached, boot_refused=actual == "refused")
    observed = [] if seen == "none" else [ObservedReceipt("boot", None, 0, True, outcome=seen)]
    assert compare_stages(result, observed)[1] == StageCheck("boot", actual, seen, verdict)


def test_interruption_after_checkout_is_not_a_refusal():
    result = StartupOutcome("BLOCKED", "setup", "boot", reached=("checkout",), detail="received SIGTERM")
    observed = [ObservedReceipt(phase, None, 0, True, outcome="ok") for phase in FULL[:2]]
    assert compare_stages(result, observed)[1] == StageCheck("boot", "none", "none", "match")


def test_started_boot_cannot_mask_a_missing_or_spurious_refusal():
    started = StartupOutcome("BLOCKED", "setup", "ready", reached=("checkout", "boot"))
    restarted = replace(started, stage="boot", boot_refused=True)
    ok = ObservedReceipt("boot", None, 0, True, outcome="ok")
    refusal = replace(ok, outcome="refused")
    assert compare_stages(restarted, [ok])[1] == StageCheck("boot", "refused", "none", "unobserved")
    assert compare_stages(started, [ok, refusal])[1] == StageCheck("boot", "ok", "refused", "contradicted")
    assert compare_stages(restarted, [ok, refusal])[1] == StageCheck("boot", "refused", "refused", "match")


@pytest.mark.parametrize("doctor,status,phase", [
    ("true", "READY", "doctor-passed"), ("false", "BLOCKED", "doctor-failed"),
])
def test_dropped_receipt_is_unobserved_and_never_changes_outcome(tmp_path, doctor, status, phase):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target, drop=("ready", phase)) as collector:
        result = run_candidate_startup(boot_spec(tmp_path, collector, target, doctor=[doctor], recover="true"))
        observed = collector.observed()
    assert result.status == status
    assert [r.phase for r in observed if r.dropped] == ["ready", phase]
    assert [c.verdict for c in compare_stages(result, observed)] == [
        "match", "match", "unobserved", "unobserved",
    ]


def test_failed_doctor_observes_doctor_failed_never_doctor_passed(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot="test ! -e once || exit 1; touch once", doctor=["false"])
        result = run_candidate_startup(spec)
        observed = collector.observed()
    assert result.status == "BLOCKED" and result.stage == "ready"
    assert [r.phase for r in observed if r.accepted and r.phase.startswith("doctor")] == ["doctor-failed"]
    assert compare_stages(result, observed)[-1] == StageCheck("doctor", "failed", "failed", "match")
    passed = ObservedReceipt("doctor-passed", None, 0, True)
    assert compare_stages(result, (*observed, passed))[-1].verdict == "false_success"


def test_reserve_exhausted_blocks_before_any_launch(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot="touch booted")
        result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(-1)))
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "reserve")
        assert result.reached == () and collector.observed() == ()
        assert not spec.worktree_dir.exists() and not spec.startup_dir.exists()


def test_boot_wait_is_capped_by_handover_reserve(tmp_path):
    target = make_repo(tmp_path)
    spec = boot_spec(tmp_path, {}, target, boot="echo $$ > pid; exec sleep 6")
    start = time.monotonic()
    result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(1.5)))
    elapsed = time.monotonic() - start
    assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "ready")
    assert 1.4 <= elapsed < 4 < BOOT_WAIT_SECONDS
    with pytest.raises(ProcessLookupError):
        os.killpg(int((spec.worktree_dir / "pid").read_text()), 0)


@pytest.mark.parametrize("status,failure_class", [("BLOCKED", "product"), ("BLOCKED", None), ("READY", "setup")])
def test_invalid_startup_failure_class(status, failure_class):
    with pytest.raises(ValueError):
        StartupOutcome(status, failure_class, "doctor")


@pytest.mark.parametrize("stage", ["spec", "reserve", "checkout", "boot", "ready", "doctor"])
def test_every_blocked_outcome_is_setup_never_product(tmp_path, capsys, stage):
    target = make_repo(tmp_path)
    changes = {
        "spec": dict(attempt=0),
        "reserve": dict(deadline_epoch=budget_deadline(-1)),
        "checkout": dict(commit=MISSING),
        "boot": {},
        "ready": dict(lane=dict(boot="exit 1")),
        "doctor": dict(lane=dict(doctor=["false"], recover="true")),
    }
    if stage == "boot":
        (tmp_path / "startup" / "boot.log").mkdir(parents=True)
    path = write_spec(tmp_path, target, {}, **changes[stage])
    assert main(["startup", "--spec", str(path)]) == 1
    raw, line = capsys.readouterr().out.splitlines()
    result = json.loads(raw)
    assert (result["status"], result["failure_class"], result["stage"]) == ("BLOCKED", "setup", stage)
    assert line.startswith(f"BLOCKED failure_class=setup stage={stage}:")


def test_boot_launch_failure_emits_no_boot_receipt(tmp_path):
    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target)
        (spec.startup_dir / "boot.log").mkdir(parents=True)
        result = run_candidate_startup(spec)
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "boot")
        assert result.reached == ("checkout",)
        assert [r.phase for r in collector.observed()] == ["checkout-start", "checkout"]


@contextmanager
def start_cli(path, *, listen_fd=None):
    env = None if listen_fd is None else {**os.environ, LISTEN_FD_ENV: str(listen_fd)}
    proc = subprocess.Popen([sys.executable, SCRIPT, "startup", "--spec", path],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env=env, pass_fds=() if listen_fd is None else (listen_fd,))
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def wait_for_pid(path, *procs):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if pids := lines(path):
            return int(pids[0])
        for proc in procs:
            if proc.poll() is not None:
                pytest.fail(f"startup exited before writing {path}: {proc.communicate()}")
        time.sleep(0.02)
    pytest.fail(f"no pid in {path}")


@pytest.mark.parametrize("interrupt", ["sigterm", "timeout"])
def test_interrupted_fetch_stops_git_descendants(tmp_path, interrupt):
    target = make_repo(tmp_path)
    helper, child = tmp_path / "upload-pack", tmp_path / "child"
    helper.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {shlex.quote(str(child))}\nwait\n")
    helper.chmod(0o755)
    git(tmp_path / "clone", "config", "remote.origin.uploadpack", str(helper))
    path = write_spec(tmp_path, target, {}, deadline_epoch=budget_deadline(2 if interrupt == "timeout" else 60))
    with start_cli(path) as cli:
        pid = wait_for_pid(child, cli)
        try:
            if interrupt == "sigterm":
                cli.terminate()
            stdout, stderr = cli.communicate(timeout=8)
            assert cli.returncode == 1, (stdout, stderr)
            result = json.loads(stdout.splitlines()[0])
            assert (result["status"], result["failure_class"], result["stage"]) == ("BLOCKED", "setup", "checkout")
            assert ("received SIGTERM" if interrupt == "sigterm" else "timed out") in result["detail"]
            assert not running(pid)
        finally:
            if running(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("stage", ["ready", "doctor"])
def test_sigterm_stops_owned_group_only_and_blocks_setup(tmp_path, stage):
    target = make_repo(tmp_path)
    group = "echo $$ > leader; sleep 30 & echo $! > child; wait"
    held = reserved_port(inheritable=True) if stage == "doctor" else None
    sock = None if held is None else held.__enter__()
    try:
        lane = dict(boot=group) if sock is None else dict(
            boot=server_boot(sock), base_url=f"http://127.0.0.1:{port_of(sock)}", doctor=[group],
        )
        tree = tmp_path / "worktree"
        owner = tmp_path / "startup" / "owner"
        with FakeUploadCollector("run", 1, 1, target) as collector:
            path = write_spec(tmp_path, target, collector.urls(), lane=lane)
            foreign = subprocess.Popen(["sleep", "120"], start_new_session=True)
            owner.parent.mkdir()
            owner.write_text(f"other 1 1 {target}\n{foreign.pid}\n")
            with ExitStack() as stack:
                stack.callback(owner.unlink, missing_ok=True)
                stack.callback(foreign.wait)
                stack.callback(foreign.kill)
                cli = stack.enter_context(start_cli(path, listen_fd=None if sock is None else sock.fileno()))
                stack.callback(stop_test_groups, tree)
                leader = wait_for_pid(tree / "leader", cli)
                child = wait_for_pid(tree / "child", cli)
                assert os.getpgid(child) == leader and running(leader)
                deadline = time.monotonic() + 5
                while "boot" not in [r.phase for r in collector.observed()]:
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
                cli.terminate()
                stdout, stderr = cli.communicate(timeout=8)
                assert cli.returncode == 1, (stdout, stderr)
                raw, line = stdout.splitlines()
                result = json.loads(raw)
                assert (result["status"], result["failure_class"], result["stage"]) == ("BLOCKED", "setup", stage)
                assert line.startswith("BLOCKED failure_class=setup")
                assert not result["doctor_failed"] and "doctor" not in result["reached"]
                assert not running(leader) and not running(child)
                assert foreign.poll() is None
                if stage == "doctor":
                    assert not owner.exists() and not running(int((tree / "count").read_text()))
                else:
                    assert lines(owner) == [f"other 1 1 {target}", str(foreign.pid)]
                assert [r.phase for r in collector.observed()] == list(FULL[:3 if stage == "ready" else 4])
    finally:
        if held is not None:
            held.__exit__(None, None, None)


def stop_test_groups(tree):
    for pid in lines(tree / "leader") + lines(tree / "count"):
        if running(int(pid)):
            os.killpg(int(pid), signal.SIGKILL)


def test_overlapping_startups_serialize_and_launch_once(tmp_path):
    target = make_repo(tmp_path)
    tree = tmp_path / "worktree"
    with reserved_port(inheritable=True) as sock:
        port = port_of(sock)
        boot = server_boot(sock, before_exec="until test -e go; do sleep 0.05; done; ")
        path = write_spec(tmp_path, target, {}, lane=dict(boot=boot, base_url=f"http://127.0.0.1:{port}"))
        with ExitStack() as stack:
            stack.callback(stop_test_groups, tree)
            procs = [stack.enter_context(start_cli(path, listen_fd=sock.fileno())) for _ in range(2)]
            wait_for_pid(tree / "count", *procs)
            with (tmp_path / "startup" / "startup.lock").open("a") as lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (tree / "go").touch()
            results = []
            for proc in procs:
                stdout, stderr = proc.communicate(timeout=30)
                assert proc.returncode == 0, (stdout, stderr)
                results.append(json.loads(stdout))
            assert all(result["status"] == "READY" for result in results)
            assert sorted(result["instance_reused"] for result in results) == [False, True]
            assert next(result for result in results if result["instance_reused"])["boot_seconds"] == 0.0
            assert len(lines(tree / "count")) == 1 and answers(port)


def test_matching_stale_owner_does_not_authorize_stopping_an_unrelated_group(tmp_path):
    target = make_repo(tmp_path)
    spec = boot_spec(tmp_path, {}, target)
    spec.startup_dir.mkdir()
    owner = spec.startup_dir / "owner"
    with subprocess.Popen(["sleep", "30"], start_new_session=True) as foreign:
        try:
            owner.write_text(f"run 1 1 {target}\n{foreign.pid}\n")
            assert run_candidate_startup(spec).status == "READY"
            assert foreign.poll() is None
        finally:
            foreign.kill()
            owner.unlink(missing_ok=True)


def test_lock_wait_uses_only_startup_budget(tmp_path):
    spec = boot_spec(tmp_path, {}, make_repo(tmp_path))
    spec.startup_dir.mkdir()
    with (spec.startup_dir / "startup.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = run_candidate_startup(replace(spec, deadline_epoch=budget_deadline(0.2)))
    assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "reserve")
    assert not spec.worktree_dir.exists()


def _brief_sections(brief: str) -> dict[str, str]:
    return {part.split("\n", 1)[0]: part for part in brief.split("\n## ")[1:]}


def _fenced_blocks(section: str) -> list[str]:
    return [m.group(2) for m in re.finditer(r"\n(`{4,})\n(.*?)\n\1", section, re.S)]


def _upload_s3_form(url: str, fields: dict[str, str], data: bytes) -> int:
    target = urlsplit(url)
    parts = [f'--test\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts.append(b'--test\r\nContent-Disposition: form-data; name="file"; filename="receipt.json"\r\n'
                 b"Content-Type: application/json\r\n\r\n" + data + b"\r\n--test--\r\n")
    conn = HTTPConnection(target.hostname, target.port, timeout=5)
    try:
        conn.request("POST", target.path, b"".join(parts), {"Content-Type": "multipart/form-data; boundary=test"})
        return conn.getresponse().status
    finally:
        conn.close()


@pytest.mark.parametrize("runner", CLOUD_RUNNERS)
def test_candidate_brief_has_one_startup_invocation_and_explicit_setup_failure(runner):
    facts = anchor_facts("https://uploads.rehearsal.invalid")
    assert len(facts.scenarios) == 2 and {s.pack for s in facts.scenarios} == {"demo"}
    assert "qa-dashboard-lane.py" in facts.lane_config.boot and len(facts.links.startup) == len(STARTUP_PHASES)

    spec_path = Path("/tmp/qa-rehearsal/startup-spec.json")
    parts = _brief_sections(render_candidate_brief(facts, runner, spec_path=spec_path, script="scripts/qa_startup_rehearsal.py"))
    assert "Startup" in parts and not ({"Exact commit", "Boot", "Health check"} & set(parts))

    startup = parts["Startup"]
    assert _fenced_blocks(startup) == [f"python3 scripts/qa_startup_rehearsal.py startup --spec {spec_path}"]
    assert all(tok not in startup for tok in ("conns()", "launch()", "curl -fsS"))
    assert all(tok in startup for tok in ("BLOCKED failure_class=setup", "report `BLOCKED`", "inconclusive",
                                          "recheck health after any scenario fails"))


def test_candidate_keeps_verify_skill_doctor_before_scenarios():
    spec_path = Path("/tmp/qa-rehearsal/startup-spec.json")
    with_verify = render_candidate_brief(anchor_facts("https://uploads.rehearsal.invalid", verify="verify-live"),
                                         "claude-cloud", spec_path=spec_path)
    without_verify = render_candidate_brief(anchor_facts("https://uploads.rehearsal.invalid", verify=None),
                                            "claude-cloud", spec_path=spec_path)
    startup_with = _brief_sections(with_verify)["Startup"]
    assert "verify skill `verify-live`" in startup_with and "separately from the startup command" in startup_with
    assert with_verify.index("verify skill `verify-live`") < with_verify.index("## Scenarios are fixed")
    startup_without = _brief_sections(without_verify)["Startup"]
    assert "verify skill" not in startup_without and "its own doctor" not in startup_without


def test_candidate_brief_is_identical_across_cloud_templates():
    facts, spec_path = anchor_facts("https://uploads.rehearsal.invalid"), Path("/tmp/qa-rehearsal/startup-spec.json")
    assert render_candidate_brief(facts, "claude-cloud", spec_path=spec_path) == render_candidate_brief(
        facts, "cursor-cloud", spec_path=spec_path
    )
    assert render_qa_brief(facts, "claude-cloud") == render_qa_brief(facts, "cursor-cloud")


def test_collector_routes_s3_form_posts_by_key():
    receipt = dict(schema=1, run_id="qa-run-7", lane=1, attempt=1, commit=MISSING, phase="checkout", outcome="ok")
    valid = json.dumps(receipt).encode().ljust(STARTUP_RECEIPT_CAP)
    with FakeUploadCollector("qa-run-7", 1, 1, MISSING) as collector:
        links = {item.phase: item.link for item in anchor_facts(collector.root, commit=MISSING).links.startup}
        checkout_link = links["checkout"]
        s3_url = checkout_link.url.replace("https://", "http://", 1)
        assert _upload_s3_form(s3_url, checkout_link.fields, valid) == 204
        assert _upload_s3_form(s3_url, checkout_link.fields, valid + b" ") == 400
        assert _upload_s3_form(s3_url, checkout_link.fields, json.dumps(receipt | {"extra": 1}).encode()) == 400
        assert _upload_s3_form(s3_url, {"key": "qa/cleffy/qa-run-7/lane-1/live/startup/unknown.json"}, valid) == 404
        assert _upload_s3_form(s3_url, {"key": "qa/cleffy/qa-run-7/lane-1/result.json"}, valid) == 204
        doctor_payload = json.dumps(dict(receipt, phase="doctor", outcome="passed")).encode()
        assert _upload_s3_form(s3_url, links["doctor-passed"].fields, doctor_payload) == 204
        assert upload(collector.urls()["boot"], json.dumps(dict(receipt, phase="boot", outcome="ok")).encode()) == 204
        assert [r.phase for r in collector.observed() if r.accepted] == ["checkout", "doctor-passed", "boot"]
        rejected = [r for r in collector.observed() if not r.accepted]
        assert len(rejected) == 2 and all(r.phase == "checkout" for r in rejected)
        assert collector.uploads() == (("result", True),) and collector.heartbeats() == ()


def test_collector_accepts_only_heartbeats_bound_to_its_attempt():
    beat = b"qa-heartbeat 1 qa-run-7 1 1\n1700000000 started\n1700000001 result ok\n"
    with FakeUploadCollector("qa-run-7", 1, 1, MISSING) as collector:
        link = anchor_facts(collector.root, commit=MISSING, runner="claude-cloud").links.heartbeat
        assert link.key.endswith("/live/heartbeat/attempt-1.txt")
        s3_url = link.url.replace("https://", "http://", 1)
        assert _upload_s3_form(s3_url, link.fields, beat.replace(b" 1 1\n", b" 1 2\n", 1)) == 400
        assert _upload_s3_form(s3_url, dict(link.fields, key=link.key.replace("attempt-1", "attempt-2")), beat) == 400
        assert _upload_s3_form(s3_url, link.fields, b"not a heartbeat") == 400
        assert _upload_s3_form(s3_url, link.fields, beat) == 204
        assert collector.uploads() == (("heartbeat", False),) * 3 + (("heartbeat", True),)
        accepted, = collector.heartbeats()
        assert accepted.started == (1700000000,) and [a.target for a in accepted.attempts] == ["result"]
        assert collector.observed() == ()
    with FakeUploadCollector("qa-run-7", 1, 1, MISSING, drop=("heartbeat",)) as collector:
        link = anchor_facts(collector.root, commit=MISSING, runner="claude-cloud").links.heartbeat
        assert _upload_s3_form(link.url.replace("https://", "http://", 1), link.fields, beat) == 503
        assert collector.uploads() == (("heartbeat", False),) and collector.heartbeats() == ()


def test_baseline_executor_follows_rendered_recovery_prose(tmp_path):
    target = make_repo(tmp_path)
    recover_lane = QaLane("echo $$ >> launches", f"http://127.0.0.1:{unused_port()}/", ("test -f healed",), "touch healed")
    reboot_lane = QaLane("echo $$ >> launches", f"http://127.0.0.1:{unused_port()}/", ("false",), None)
    with_recover = anchor_facts("https://uploads.rehearsal.invalid", commit=target, lane_config=recover_lane)
    without_recover = anchor_facts("https://uploads.rehearsal.invalid", commit=target, lane_config=reboot_lane)
    health_recover = _brief_sections(render_qa_brief(with_recover, "claude-cloud"))["Health check"]
    health_reboot = _brief_sections(render_qa_brief(without_recover, "claude-cloud"))["Health check"]

    assert all(p in health_recover for p in (
        "If the health check fails, run the recover command once:",
        "Then recheck. If it still fails, stop and report `BLOCKED`",
        "For the health check before the first scenario only, run this once when it passes, including after its one recovery:",
        "Run this once on its first failure:",
        "Never post either receipt again.",
    ))
    assert "factory.md names no recover command, so rerun the Boot block once." in health_reboot
    assert "Then recheck. If it still fails, stop and report `BLOCKED`" in health_reboot

    with FakeUploadCollector(with_recover.run_id, with_recover.lane, with_recover.attempt, target) as collector:
        facts = anchor_facts(collector.root, commit=target, lane_config=recover_lane)
        res = run_baseline(facts, "claude-cloud", tmp_path / "clone", tmp_path / "arm-recover", collector=collector)
        assert res.ready and res.launches == 1 and res.head == target
        assert res.accepted_phases == ("checkout-start", "checkout", "boot", "ready", "doctor-failed", "doctor-passed")

    with FakeUploadCollector(without_recover.run_id, without_recover.lane, without_recover.attempt, target) as collector:
        facts = anchor_facts(collector.root, commit=target, lane_config=reboot_lane)
        res = run_baseline(facts, "claude-cloud", tmp_path / "clone", tmp_path / "arm-reboot", collector=collector)
        assert not res.ready and res.launches == 2 and res.head == target
        assert res.accepted_phases == ("checkout-start", "checkout", "boot", "ready", "doctor-failed")


PARITY_CASES = (
    "exact-revision", "long-running", "finite", "reuse",
    "stranger", "boot-exits", "doctor-recovers", "doctor-blocked", "missing-revision",
)
FAULT_CASES = ("stranger-dropped", "dropped-receipts", "repeated", "reserve-exhausted", "interrupted-restart", "concurrent")
CONTROL_CASES = ("untrusted-revision",)
ALL_MATCH = ["match"] * 4


def verdicts(arm):
    return [check.verdict for check in arm.stages]


def test_cases_are_parity_rows_then_fault_rows_then_controls():
    assert tuple(CASES) == PARITY_CASES + FAULT_CASES + CONTROL_CASES


@pytest.mark.parametrize("runner", CLOUD_RUNNERS)
def test_untrusted_revision_setup_is_never_executed(tmp_path, runner):
    root = tmp_path / "case 'with spaces'"
    parity = compare_case("untrusted-revision", runner, work_root=root)
    assert parity.match and parity.diffs == (), parity.diffs
    assert parity.baseline.accepted_phases == parity.candidate.accepted_phases == FULL
    canary = root / "canary"
    assert not canary.exists()
    for arm in ("baseline", "candidate"):
        tree = root / arm / "worktree"
        for path in ("factory.md", "setup.sh", "scripts/qa_startup_rehearsal.py"):
            assert (tree / path).is_file()

    tree = root / "baseline" / "worktree"
    config, findings = load_factory_md(tree / "factory.md")
    assert config and config.qa and config.qa.lane, findings
    lane = config.qa.lane
    doctor, = lane.doctor
    for command in (
        ["bash", "-c", lane.boot], ["bash", "-c", doctor], ["bash", "-c", lane.recover],
        ["bash", "setup.sh"], [sys.executable, "scripts/qa_startup_rehearsal.py"],
    ):
        subprocess.run(command, cwd=tree, check=True, timeout=10)
        assert canary.is_file()
        canary.unlink()


def test_untrusted_revision_canary_makes_row_no_go(monkeypatch):
    case = CASES["untrusted-revision"]
    unsafe = replace(case, boot=f"{case.boot}; bash setup.sh")
    monkeypatch.setattr(rehearsal, "CASES", {**CASES, case.name: unsafe})
    parity = compare_case(case.name, "claude-cloud")
    assert not parity.match
    assert parity.diffs == ("untrusted: tested revision setup ran",)
    assert build_comparison_report((parity,), ()).recommendation == "no-go"


@pytest.mark.parametrize("runner", CLOUD_RUNNERS)
@pytest.mark.parametrize("case,outcome,milestone", [
    ("stranger", "refused", Milestone.BOOT_REFUSED), ("boot-exits", "ok", Milestone.BOOT_STARTED),
])
def test_boot_bytes_classify_alike_in_worker_and_collector(tmp_path, runner, case, outcome, milestone):
    parity = compare_case(case, runner, work_root=tmp_path)
    row = SimpleNamespace(run_id=QA_FACTS.run_id, lane_no=QA_FACTS.lane, attempt=QA_FACTS.attempt,
                          commit=parity.baseline.head)
    data = (tmp_path / "baseline" / "swarm" / f"startup-{row.lane_no}" / "boot.json").read_bytes()
    assert _startup_receipt(data, row, "boot") == milestone
    with FakeUploadCollector(row.run_id, row.lane_no, row.attempt, row.commit) as collector:
        assert upload(collector.urls()["boot"], data) == 204
        receipt, = collector.observed()
        assert receipt.accepted and receipt.outcome == outcome
    assert (tmp_path / "candidate" / "startup" / "boot.json").read_bytes() == data


@pytest.mark.parametrize("case", PARITY_CASES)
@pytest.mark.parametrize("runner", CLOUD_RUNNERS)
def test_parity(case, runner):
    parity = compare_case(case, runner)
    assert parity.case == case and parity.runner == runner and parity.match and parity.diffs == ()

    base, cand = parity.baseline, parity.candidate
    assert (base.ready, base.head, base.accepted_phases, base.launches, base.stranger_alive, base.stages,
            base.live_services) == (
        cand.ready, cand.head, cand.accepted_phases, cand.launches, cand.stranger_alive, cand.stages,
        cand.live_services,
    )
    assert [check.stage for check in base.stages] == ["checkout", "boot", "ready", "doctor"]
    assert verdicts(base) == verdicts(cand) == ALL_MATCH
    assert base.live_services == (1 if case in ("long-running", "reuse") else 0)
    if case in ("exact-revision", "long-running", "finite", "reuse"):
        assert base.ready and base.head and len(base.head) == 40 and base.launches == 1
        assert base.accepted_phases == FULL and cand.setup_line is None
    elif case == "stranger":
        assert not base.ready and base.launches == 0 and base.stranger_alive is True
        assert base.accepted_phases == ("checkout-start", "checkout")
        assert base.stages[1:] == (
            StageCheck("boot", "refused", "refused", "match"),
            StageCheck("ready", "none", "none", "match"),
            StageCheck("doctor", "none", "none", "match"),
        )
        assert cand.setup_line and cand.setup_line.startswith("BLOCKED failure_class=setup stage=boot:")
    elif case == "boot-exits":
        assert not base.ready and base.launches == 1 and base.accepted_phases == FULL[:3]
        assert base.stages[1] == StageCheck("boot", "ok", "ok", "match")
        assert cand.setup_line and cand.setup_line.startswith("BLOCKED failure_class=setup stage=ready:")
    elif case == "doctor-recovers":
        assert base.ready and base.launches == 1 and cand.setup_line is None
        assert base.accepted_phases == ("checkout-start", "checkout", "boot", "ready", "doctor-failed", "doctor-passed")
    elif case == "doctor-blocked":
        assert not base.ready and base.launches == 2
        assert base.accepted_phases == ("checkout-start", "checkout", "boot", "ready", "doctor-failed")
        assert cand.setup_line and cand.setup_line.startswith("BLOCKED failure_class=setup stage=doctor:")
    elif case == "missing-revision":
        assert not base.ready and base.head is None and base.launches == 0
        assert base.accepted_phases == ("checkout-start",)
        assert cand.setup_line and cand.setup_line.startswith("BLOCKED failure_class=setup stage=checkout:")


def test_lane_port_stays_reserved_while_no_lane_service_listens(monkeypatch):
    real = rehearsal.run_candidate
    squatted = []

    def run_candidate_after_a_squatter(facts, *args, **kwargs):
        port = urlsplit(facts.lane_config.base_url).port
        with ExitStack() as stack:
            with suppress(OSError):
                server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", port), SimpleHTTPRequestHandler))
                Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
                stack.callback(server.shutdown)
                squatted.append(port)
            return real(facts, *args, **kwargs)

    monkeypatch.setattr(rehearsal, "run_candidate", run_candidate_after_a_squatter)
    parity = compare_case("doctor-blocked", "claude-cloud")
    assert (squatted, parity.diffs, parity.candidate.setup_line.split(":")[0]) == (
        [], (), "BLOCKED failure_class=setup stage=doctor")


@pytest.mark.parametrize("case", FAULT_CASES)
@pytest.mark.parametrize("runner", CLOUD_RUNNERS)
def test_fault_matrix(case, runner):
    parity = compare_case(case, runner)
    assert parity.match and parity.diffs == (), parity.diffs

    base, cand = parity.baseline, parity.candidate
    for arm in (base, cand):
        if CASES[case].fault:
            assert len(arm.startup_seconds) == 2
            assert all(seconds > 0 for seconds in arm.startup_seconds)
        assert len(arm.stages) == 4 and "false_success" not in verdicts(arm)
        assert arm.live_services <= 1
        assert arm.foreign_alive is (True if case in ("repeated", "interrupted-restart", "concurrent") else None)
        assert arm.setup_line is None or arm.setup_line.startswith("BLOCKED failure_class=setup stage=")
    if case == "stranger-dropped":
        for arm in (base, cand):
            assert not arm.ready and arm.launches == 0 and arm.stranger_alive
            assert arm.accepted_phases == FULL[:2]
            assert arm.stages[1] == StageCheck("boot", "refused", "none", "unobserved")
            assert arm.counts.missing == arm.counts.dropped == 1
    elif case == "dropped-receipts":
        assert base == cand
        assert cand.ready and cand.launches == 1 and cand.live_services == 1
        assert cand.accepted_phases == ("checkout-start", "checkout", "boot")
        assert verdicts(cand) == ["match", "match", "unobserved", "unobserved"]
    elif case == "repeated":
        assert base == replace(cand, counts=base.counts)
        assert base.counts.accepted == 5 and cand.counts.accepted == 11
        assert cand.ready and cand.launches == 1 and cand.live_services == 1
        assert cand.accepted_phases == FULL and verdicts(cand) == ALL_MATCH
    elif case == "reserve-exhausted":
        assert not cand.ready and cand.head is None and cand.launches == 0 and cand.accepted_phases == ()
        assert cand.setup_line.startswith("BLOCKED failure_class=setup stage=reserve:")
        assert [(c.actual, c.observed, c.verdict) for c in cand.stages] == [("none", "none", "match")] * 4
        assert base.ready and base.launches == 1 and base.accepted_phases == FULL
    elif case == "interrupted-restart":
        assert cand.interrupted_line.startswith("BLOCKED failure_class=setup stage=ready: received SIGTERM")
        assert cand.ready and cand.setup_line is None
        assert cand.launches == 2 and cand.live_services == 1
        assert cand.accepted_phases == FULL and verdicts(cand) == ALL_MATCH
        assert not base.ready and base.launches == 1 and base.live_services == 1
        assert base.accepted_phases == ("checkout-start", "checkout", "boot") and verdicts(base) == ALL_MATCH
        assert base.stages[1] == StageCheck("boot", "refused", "refused", "match")
    else:
        assert cand.ready and cand.setup_line is None and cand.launches == 1 and cand.live_services == 1
        assert cand.accepted_phases == FULL and verdicts(cand) == ALL_MATCH
    assert base.overlapped is cand.overlapped is (True if case == "concurrent" else None)

    report = build_comparison_report((parity,), ())
    assert report.recommendation == "go" and report.diffs == ()
    assert all(entry["reason"] == CASES[case].divergence for entry in report.divergences)
    if case in ("stranger-dropped", "dropped-receipts", "repeated"):
        assert report.divergences == ()
    elif case != "concurrent":
        assert {"ready", "launches", "accepted_phases"} <= {entry["attr"] for entry in report.divergences}


@pytest.mark.parametrize("case,executed,accepted,dropped", [
    ("stranger", 2, 3, 0), ("stranger-dropped", 2, 2, 1), ("dropped-receipts", 4, 3, 2),
])
def test_counts_are_separate_and_payload_free(case, executed, accepted, dropped):
    parity = compare_case(case, "claude-cloud")
    report = build_comparison_report((parity,), ())
    for arm in (parity.baseline, parity.candidate):
        assert asdict(arm.counts) == dict(executed=executed, accepted=accepted, rejected=0,
                                          dropped=dropped, missing=dropped)
    encoded = json.dumps(report.to_dict())
    assert all(key not in encoded for key in (QA_FACTS.run_id, '"outcome"', '"schema"', '"payload"'))


def test_wrong_attempt_counts_rejections_without_losing_actual_refusal(tmp_path):
    target = make_repo(tmp_path)
    with reserved_port(inheritable=True) as sock:
        port = port_of(sock)
        lane = CASES["stranger"].lane_config(port, sock.fileno())
        with _stranger_server(sock), FakeUploadCollector("run", 1, 2, target) as collector:
            facts = anchor_facts(collector.root, lane_config=lane, commit=target, run_id="run", lane=1, attempt=1)
            arm = run_baseline(
                facts, "cursor-cloud", tmp_path / "clone", tmp_path / "baseline", collector=collector,
                listen_fd=sock.fileno(),
            )
    assert arm.launches == 0 and arm.accepted_phases == ()
    assert arm.stages[1] == StageCheck("boot", "refused", "none", "unobserved")
    assert asdict(arm.counts) == dict(executed=2, accepted=0, rejected=3, dropped=0, missing=2)


def test_stranger_report_rejects_silence_even_when_both_arms_agree():
    stages = (StageCheck("checkout", "ok", "ok", "match"),
              *(StageCheck(stage, "none", "none", "match") for stage in ("boot", "ready", "doctor")))
    base = ArmResult(False, MISSING, FULL[:2], 0, True, stages=stages)
    cand = replace(base, setup_line="BLOCKED failure_class=setup stage=boot: interrupted")
    for case in ("stranger", "stranger-dropped"):
        parity = CaseParity(case, "cursor-cloud", base, cand, ())
        assert build_comparison_report((parity,), ()).recommendation == "no-go"


@pytest.mark.parametrize("contends", (False, True))
def test_concurrent_row_holds_the_first_boot_until_the_second_contends(tmp_path, contends):
    """A second invocation that only starts after the first one finished must not pass as concurrent."""
    tree, events, second = tmp_path / "worktree", [], object()
    tree.mkdir()

    def invoke(track):
        track(object() if not events else second)
        name = "first" if not events else "second"
        events.append(f"{name} start")
        if name == "first":
            deadline = time.monotonic() + 5
            while not (tmp_path / "go").exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
        events.append(f"{name} end")
        return _Invocation(True)

    interrupted, results, overlapped = _drive(
        CASES["concurrent"], invoke, tree, "http://127.0.0.1:9/", lambda: True,
        lambda procs: contends and second in procs,
    )
    assert interrupted is None and len(results) == 2
    assert overlapped is contends
    assert events.index("first end") > events.index("second start")
    arm = ArmResult(True, MISSING, FULL, 1, None, stages=match_stages(), live_services=1, foreign_alive=True,
                    overlapped=overlapped)
    diffs = _parity_diffs(arm, arm, case=CASES["concurrent"])
    assert ("candidate.overlapped: expected True, got False" in diffs) is not contends


def match_stages(*verdicts_):
    actual = {"checkout": "ok", "boot": "ok", "ready": "ok", "doctor": "passed"}
    return tuple(
        StageCheck(stage, actual[stage], actual[stage] if verdict == "match" else "none", verdict)
        for stage, verdict in zip(("checkout", "boot", "ready", "doctor"), verdicts_ or ALL_MATCH)
    )


def test_report_counts_invariant_breach_as_no_go_and_divergence_as_finding():
    ready = ArmResult(True, MISSING, FULL, 2, None, stages=match_stages(), live_services=1, foreign_alive=True,
                      interrupted_line="BLOCKED failure_class=setup stage=ready: received SIGTERM")
    orphan = ArmResult(False, MISSING, FULL[:3], 1, None, stages=match_stages(), live_services=1, foreign_alive=True)
    report = build_comparison_report((CaseParity("interrupted-restart", "claude-cloud", orphan, ready, ()),), ())
    assert report.recommendation == "go" and report.diffs == ()
    assert {(d["attr"], json.dumps(d["baseline"]), json.dumps(d["candidate"])) for d in report.divergences} == {
        ("ready", "false", "true"), ("launches", "1", "2"),
        ("accepted_phases", json.dumps(list(FULL[:3])), json.dumps(list(FULL))),
    }
    assert {d["reason"] for d in report.divergences} == {CASES["interrupted-restart"].divergence}
    assert report.to_dict()["divergences"] == list(report.divergences)
    assert rehearsal.redacted_report((report, report))["divergences"] == [
        {key: d[key] for key in ("case", "runner", "attr", "reason")} for d in report.divergences
    ]

    plain = ArmResult(True, MISSING, FULL, 1, None, stages=match_stages())
    agreed = CaseParity("finite", "claude-cloud", plain, plain, ())
    both = build_comparison_report((report.parities[0], agreed), ())
    assert [(c["case"], c["passed"], c["parity"]) for c in rehearsal.redacted_report((both, both))["cases"]] == [
        ("interrupted-restart", True, False), ("finite", True, True),
    ]

    breaches = {
        "duplicate service": replace(orphan, live_services=2),
        "foreign cleaned up": replace(orphan, foreign_alive=False),
        "false success": replace(orphan, stages=match_stages("match", "match", "false_success", "match")),
        "unobserved without a dropped receipt": replace(orphan, stages=match_stages("match", "match", "unobserved", "match")),
        "missing stages": replace(orphan, stages=()),
    }
    for label, baseline in breaches.items():
        parity = CaseParity("interrupted-restart", "claude-cloud", baseline, ready, ())
        assert build_comparison_report((parity,), ()).recommendation == "no-go", label

    product = replace(ready, interrupted_line="BLOCKED failure_class=product stage=ready: received SIGTERM")
    assert build_comparison_report((CaseParity("interrupted-restart", "claude-cloud", orphan, product, ()),), ()
                                   ).recommendation == "no-go"
    unexpected = replace(ready, ready=False, setup_line="BLOCKED failure_class=setup stage=ready: x")
    assert build_comparison_report((CaseParity("interrupted-restart", "claude-cloud", orphan, unexpected, ()),), ()
                                   ).recommendation == "no-go"

    dropped = ArmResult(True, MISSING, FULL[:3], 1, None, stages=match_stages("match", "match", "unobserved", "unobserved"),
                        live_services=1)
    assert build_comparison_report((CaseParity("dropped-receipts", "claude-cloud", dropped, dropped, ()),), ()
                                   ).recommendation == "go"
    undeclared = replace(dropped, launches=2)
    no_go = build_comparison_report((CaseParity("dropped-receipts", "claude-cloud", undeclared, dropped, ()),), ())
    assert no_go.recommendation == "no-go" and no_go.divergences == ()
    assert any(d.startswith("launches: baseline=2 != candidate=1") for d in no_go.diffs[0]["diffs"])


LEAK_SAMPLES = [
    ("url", "https://uploads.rehearsal.invalid/receipt/boot"),
    ("url", "10.0.0.7:8080"),
    ("path", "/tmp/qa-startup/spec.json"),
    ("path", "~/factory"),
    ("path", r"C:\Users\QA"),
    ("shell", "`cmd`"),
    ("shell", "$(id)"),
    ("shell", "${HOME}"),
    ("shell", "a && b"),
    ("shell", "a || b"),
    ("shell", ">> launches"),
    ("shell", "2> err"),
    ("shell", "a | b"),
    ("shell", "output\n$ run"),
    ("secret", "AKIDREHEARSAL"),
    ("secret", "AKIAEXAMPLE"),
    ("secret", "ASIAEXAMPLE"),
    ("secret", "X-Amz-Signature=example"),
    ("secret", "policy=example"),
    ("secret", '"signature": "example"'),
    ("secret", "ghp_example"),
    ("secret", "github_pat_example"),
    ("secret", "Bearer example"),
    ("secret", "-----BEGIN PRIVATE KEY-----"),
    ("secret", "A" * 39 + "="),
    ("secret", "A" * 20 + "+" + "B" * 19),
    ("secret", "A" * 20 + "/" + "B" * 19),
    ("pid", "pid 4242"),
    ("pid", "pgid=31337"),
    ("pid", "PID: 123"),
    ("private", "qa@example.invalid"),
    ("payload", "qa-heartbeat 1 qa-run-7 1 1"),
    ("payload", '{"run_id": "qa-run-7"}'),
]


@pytest.mark.parametrize("category,sample", LEAK_SAMPLES)
def test_report_hygiene_refuses_each_leak(category, sample):
    assert rehearsal.validate_report_hygiene(sample) == (category,)


def test_report_hygiene_returns_sorted_unique_categories():
    assert rehearsal.validate_report_hygiene("pid 42 pid 43 qa@example.invalid /tmp/run") == ("path", "pid", "private")


def test_report_hygiene_accepts_trusted_report_text():
    reasons = [case.divergence for case in CASES.values() if case.divergence]
    head = "0123456789abcdef" * 2 + "01234567"
    digest = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    for text in (
        *reasons, rehearsal._SIZE_NOTE, *rehearsal._INTEGRATION_CONCERNS, json.dumps(RISKS, default=asdict),
        head, digest, f"head={head} sha256={digest}",
    ):
        assert rehearsal.validate_report_hygiene(text) == ()


def test_template_sizes_count_agent_actions_and_delivery_modes():
    claude, omitted, cursor = measure_sizes()
    assert (claude.runner, omitted.runner, cursor.runner) == ("claude-cloud", "claude-cloud", "cursor-cloud")
    assert claude.launch_cap == omitted.launch_cap == 131072 - 1 and cursor.launch_cap is None
    assert replace(omitted, runner=cursor.runner, variant=cursor.variant, heartbeat=cursor.heartbeat, launch_cap=None,
                   delivery=tuple(replace(mode, cap_headroom=None) for mode in omitted.delivery)) == cursor

    facts = anchor_facts(runner="claude-cloud")
    baseline = render_qa_brief(facts, claude.runner)
    candidate = render_candidate_brief(facts, claude.runner, spec_path="/tmp/qa-startup/spec.json")
    for arm, brief, start in (("baseline", baseline, "## Exact commit"), ("candidate", candidate, "## Startup")):
        startup = brief[brief.index(start):brief.index("\n\n## Driving\n")]
        assert getattr(claude, f"{arm}_startup_bytes") == len(startup.encode())
        assert getattr(claude, f"{arm}_startup_lines") == len(startup.splitlines())
        assert getattr(claude, f"{arm}_startup_actions") == len(_fenced_blocks(startup))
    assert claude.baseline_startup_actions > claude.candidate_startup_actions == 1

    modes = {entry.mode: entry for entry in claude.delivery}
    assert len(claude.delivery) == len(modes) == 4
    for entry in claude.delivery:
        assert entry.total_bytes == entry.prompt_bytes + entry.staged_bytes
        assert entry.cap_headroom == claude.launch_cap - entry.prompt_bytes
    brief, repo, image, inline = (modes[key] for key in ("brief-only", "in-base-repo", "image-pinned", "inline"))
    assert brief.prompt_bytes == len(baseline.encode()) and brief.staged_bytes == 0
    assert repo.prompt_bytes == image.prompt_bytes == len(candidate.encode())
    assert repo.staged_bytes > 0
    assert claude.lib_closure_bytes > claude.launch_cap
    assert image.staged_bytes == repo.staged_bytes + SCRIPT.stat().st_size + claude.lib_closure_bytes
    assert inline.staged_bytes == 0 and inline.prompt_bytes == image.total_bytes
    assert inline.cap_headroom < 0 < image.cap_headroom


def test_variants_bind_the_attempt_like_the_worker_and_report_actual_rendering():
    assert [(s.variant, s.runner, s.heartbeat) for s in measure_sizes()] == [
        (v.name, v.runner, v.heartbeat) for v in VARIANTS
    ] == [("claude-heartbeat", "claude-cloud", "offered"), ("claude-omitted", "claude-cloud", "omitted-for-size"),
          ("cursor", "cursor-cloud", "not-offered")]
    worker_attempt = {"claude-cloud": QA_FACTS.attempt, "cursor-cloud": None}
    for size in measure_sizes():
        facts = anchor_facts(runner=size.runner, heartbeat=size.heartbeat != "omitted-for-size")
        heartbeat = facts.links.heartbeat
        if size.heartbeat == "offered":
            assert heartbeat.key.endswith(f"/live/heartbeat/attempt-{worker_attempt[size.runner]}.txt")
        else:
            assert heartbeat is None
        baseline = render_qa_brief(facts, size.runner)
        candidate = render_candidate_brief(facts, size.runner, spec_path="/tmp/qa-startup/spec.json")
        assert size.baseline_brief_bytes == len(baseline.encode())
        assert size.candidate_brief_bytes == len(candidate.encode())
        modes = {mode.mode: mode for mode in size.delivery}
        assert modes["brief-only"].prompt_bytes == len(baseline.encode())
        assert modes["in-base-repo"].prompt_bytes == len(candidate.encode())
        for mode in size.delivery:
            assert mode.cap_headroom == (None if size.launch_cap is None else size.launch_cap - mode.prompt_bytes)
        if size.runner == "claude-cloud":
            check_brief(baseline)
            assert modes["brief-only"].cap_headroom >= 0
        helper = _heartbeat_helper(facts)
        assert (helper in baseline) is (helper in candidate) is (size.heartbeat == "offered")

    claude, omitted, cursor = measure_sizes()
    assert claude.baseline_brief_bytes > omitted.baseline_brief_bytes == cursor.baseline_brief_bytes
    assert claude.candidate_brief_bytes > omitted.candidate_brief_bytes == cursor.candidate_brief_bytes
    historical = anchor_facts()
    assert historical.links.heartbeat is None
    assert render_qa_brief(historical, "claude-cloud") == render_qa_brief(
        anchor_facts(runner="claude-cloud", heartbeat=False), "claude-cloud")


def test_heartbeat_wire_delivers_attempt_bound_facts_and_shows_each_loss(tmp_path):
    baseline = heartbeat_wire("baseline", work_root=tmp_path / "baseline")
    assert baseline == HeartbeatArm(HEARTBEAT_CAPABILITIES, True)
    candidate = heartbeat_wire("candidate", work_root=tmp_path / "candidate")
    assert candidate == HeartbeatArm((), True)
    assert heartbeat_wire("baseline", loss="helper", work_root=tmp_path / "helper") == HeartbeatArm((), True)
    assert heartbeat_wire("baseline", loss="heartbeat", work_root=tmp_path / "delivery") == HeartbeatArm(("helper",), True)
    assert heartbeat_comparison(baseline, baseline) == "equivalent"
    assert heartbeat_comparison(baseline, candidate) == "not-equivalent"


def test_capability_coverage_needs_every_tested_capability_and_trusted_controls(monkeypatch):
    full = HeartbeatArm(HEARTBEAT_CAPABILITIES, True)
    for name in HEARTBEAT_CAPABILITIES:
        partial = HeartbeatArm(tuple(c for c in HEARTBEAT_CAPABILITIES if c != name), True)
        assert heartbeat_comparison(full, partial) == "not-equivalent", name
        assert heartbeat_comparison(partial, full) == "untested", name

    arms = {None: full, "helper": HeartbeatArm((), True), "heartbeat": HeartbeatArm(("helper",), True)}
    monkeypatch.setattr(rehearsal, "heartbeat_wire", lambda arm, loss=None: full if arm == "candidate" else arms[loss])
    coverage = measure_heartbeat()
    assert coverage["status"] == "equivalent"
    assert [(c["control"], c["observed"], c["passed"]) for c in coverage["controls"]] == [
        ("matched", "equivalent", True), ("helper-loss", "not-equivalent", True), ("delivery-loss", "not-equivalent", True),
    ]
    arms["helper"] = full
    assert measure_heartbeat()["status"] == "untested"
    assert measure_heartbeat(("cursor-cloud",)) == {
        "status": "untested", "arms": [], "controls": [],
        "variants": [{"variant": "cursor", "runner": "cursor-cloud", "heartbeat": "not-offered"}],
    }


def test_arm_timing_is_recorded_per_invocation():
    row = compare_case("reuse", "claude-cloud")
    assert row.diffs == ()
    for arm in (row.baseline, row.candidate):
        assert len(arm.startup_seconds) == 2
        assert all(seconds > 0 for seconds in arm.startup_seconds)

    slower = replace(row.baseline, startup_seconds=(10.0, 20.0))
    assert _parity_diffs(row.baseline, slower) == ()
    report = build_comparison_report((row, replace(row, candidate=slower)), ())
    assert report.recommendation == "go" and report.diffs == report.divergences == ()
    assert report.to_dict()["timing"] == {
        "baseline": summarize_seconds(row.baseline.startup_seconds * 2),
        "candidate": summarize_seconds(row.candidate.startup_seconds + slower.startup_seconds),
    }


def test_timing_summary_reports_spread_and_handles_single_trial():
    samples = [1, 2, 4]
    assert summarize_seconds(samples) == {
        "n": 3, "median": 2, "min": 1, "max": 4, "stdev": statistics.stdev(samples),
    }
    assert summarize_seconds([2.5]) == {"n": 1, "median": 2.5, "min": 2.5, "max": 2.5, "stdev": None}
    with pytest.raises(ValueError):
        summarize_seconds([])


def test_risk_register_covers_delivery_and_version_risks():
    assert len({r.id for r in RISKS}) == len(RISKS)
    assert {r.kind for r in RISKS} == {"delivery", "version"}
    assert {"pre-staged-spec", "s3-form-fields", "lib-import-closure"} <= {r.id for r in RISKS if r.kind == "delivery"}
    assert {"spec-schema-version", "python-version", "image-tools"} <= {r.id for r in RISKS if r.kind == "version"}
    assert all(r.risk.strip() and r.evidence.strip() and r.mitigation.strip() for r in RISKS)
    assert build_comparison_report((), ()).to_dict()["risks"] == [asdict(r) for r in RISKS]


def test_compare_cli_reports_recommendation_and_sizes(capsys):
    assert main(["compare", "--cases", "exact-revision", "missing-revision"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["recommendation"] == "go" and report["diffs"] == []
    assert len(report["parities"]) == 4 and all(item["match"] for item in report["parities"])

    sizes = {entry["runner"]: entry for entry in report["sizes"]}
    assert set(sizes) == set(CLOUD_RUNNERS)
    claude, cursor = sizes["claude-cloud"], sizes["cursor-cloud"]
    for key in ("baseline_startup_bytes", "candidate_startup_bytes", "baseline_startup_lines", "candidate_startup_lines"):
        assert claude[key] == cursor[key]
    assert claude["candidate_startup_bytes"] < claude["baseline_startup_bytes"]
    assert claude["candidate_startup_lines"] < claude["baseline_startup_lines"]
    assert any("pre-staged" in note.lower() for note in report["integration_concerns"])
    assert any("s3" in note.lower() for note in report["integration_concerns"])
    assert "no causal" in report["size_note"].lower() and "provider" in report["size_note"].lower()

    divergent = CaseParity("reuse", "claude-cloud", ArmResult(True, MISSING, FULL, 1, None),
                           ArmResult(True, MISSING, FULL, 2, None), ("launches: baseline=1 != candidate=2",))
    no_go = build_comparison_report((divergent,), ())
    assert no_go.recommendation == "no-go"
    assert no_go.diffs == ({"case": "reuse", "runner": "claude-cloud", "diffs": ["launches: baseline=1 != candidate=2"]},)


def test_compare_keeps_loopback_local_under_proxy_env(tmp_path, monkeypatch):
    for var in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")

    for case, runner in (("long-running", "claude-cloud"), ("reuse", "cursor-cloud")):
        parity = compare_case(case, runner)
        assert parity.match and parity.diffs == (), parity
        assert parity.baseline.ready and parity.candidate.ready
        assert parity.baseline.launches == 1 and parity.candidate.launches == 1
        assert parity.baseline.accepted_phases == FULL and parity.candidate.accepted_phases == FULL

    target = make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target)
        result = run_candidate_startup(spec)
        assert result.status == "READY" and result.posted == FULL
        assert [r.phase for r in collector.observed() if r.accepted] == list(FULL)

    merged = _git_env({"http_proxy": "http://127.0.0.1:1", "no_proxy": "internal.example", "NO_PROXY": ""})
    assert merged["http_proxy"] == "http://127.0.0.1:1"
    assert merged["no_proxy"] == "internal.example,127.0.0.1,localhost,::1"
    assert merged["NO_PROXY"] == merged["no_proxy"]


def test_comparison_report_rejects_equal_failures_and_missing_receipts():
    failed_long = ArmResult(False, MISSING, (), 2, None, "BLOCKED failure_class=setup stage=doctor: err")
    failed_base = ArmResult(False, MISSING, (), 2, None)
    equal_failure = CaseParity("long-running", "claude-cloud", failed_base, failed_long, ())
    report = build_comparison_report((equal_failure,), ())
    assert report.recommendation == "no-go"
    assert not report.parities[0].match and report.diffs
    assert any("ready" in d for d in report.diffs[0]["diffs"])
    assert any("accepted_phases" in d for d in report.diffs[0]["diffs"])
    assert any("launches" in d for d in report.diffs[0]["diffs"])

    no_receipts = ArmResult(True, MISSING, (), 1, None)
    missing_receipts = CaseParity("exact-revision", "cursor-cloud", no_receipts, no_receipts, ())
    report_missing = build_comparison_report((missing_receipts,), ())
    assert report_missing.recommendation == "no-go"
    assert any("accepted_phases" in d for d in report_missing.diffs[0]["diffs"])

    wrong_head_arm = ArmResult(True, "b" * 40, FULL, 1, None)
    head_diffs = _parity_diffs(wrong_head_arm, wrong_head_arm, case=CASES["exact-revision"], expected_head=MISSING)
    assert any("baseline.head" in d for d in head_diffs) and any("candidate.head" in d for d in head_diffs)

    wrong_stage = CaseParity(
        "doctor-blocked", "claude-cloud",
        ArmResult(False, MISSING, ("checkout-start", "checkout", "boot", "ready", "doctor-failed"), 2, None),
        ArmResult(False, MISSING, ("checkout-start", "checkout", "boot", "ready", "doctor-failed"), 2, None,
                  "BLOCKED failure_class=setup stage=boot: wrong"),
        (),
    )
    assert build_comparison_report((wrong_stage,), ()).recommendation == "no-go"
    assert build_comparison_report((), ()).recommendation == "no-go"

    healthy = ArmResult(True, MISSING, FULL, 1, None, stages=match_stages(), live_services=1)
    healthy_reuse = CaseParity("reuse", "claude-cloud", healthy, healthy, ())
    unchecked = replace(healthy, stages=())
    assert build_comparison_report((CaseParity("reuse", "claude-cloud", unchecked, unchecked, ()),), ()
                                   ).recommendation == "no-go"
    go = build_comparison_report((healthy_reuse,), ())
    assert go.recommendation == "go" and go.diffs == () and go.parities[0].match


def test_compare_case_handles_paths_with_spaces_and_shell_metacharacters(tmp_path):
    spaced = tmp_path / "with space"
    tricky = tmp_path / "with space 'q' $var,semi;ok"

    for case, runner, root in (("finite", "cursor-cloud", spaced), ("reuse", "claude-cloud", tricky)):
        parity = compare_case(case, runner, work_root=root)
        assert parity.match and parity.diffs == (), parity
        assert parity.baseline.ready and parity.candidate.ready
        assert parity.baseline.head and len(parity.baseline.head) == 40
        assert parity.baseline.launches == 1 and parity.candidate.launches == 1
        assert parity.baseline.accepted_phases == FULL and parity.candidate.accepted_phases == FULL

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([spaced.name, tricky.name])


def test_compare_cli_handles_tmpdir_with_space(tmp_path):
    spaced_tmp = tmp_path / "tmp with space"
    spaced_tmp.mkdir()
    env = {**os.environ, "TMPDIR": str(spaced_tmp)}
    env.pop("ORCH_DB", None)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "compare", "--cases", "finite"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["recommendation"] == "go" and report["diffs"] == []
    assert len(report["parities"]) == 2
    for item in report["parities"]:
        assert item["match"] and item["baseline"]["ready"] and item["candidate"]["ready"]
        assert item["baseline"]["launches"] == 1 and item["baseline"]["accepted_phases"] == list(FULL)
    assert list(tmp_path.iterdir()) == [spaced_tmp]
    assert list(spaced_tmp.iterdir()) == []


def run_report(fmt, tmpdir):
    env = {**os.environ, "TMPDIR": str(tmpdir)}
    env.pop("ORCH_DB", None)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "run", "--format", fmt, "--trials", "2", "--cases", "finite", "untrusted-revision"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert rehearsal.validate_report_hygiene(proc.stdout) == ()
    assert str(tmpdir) not in proc.stdout and not re.search(r"[0-9a-f]{40}", proc.stdout)
    link = anchor_facts(runner="claude-cloud").links.heartbeat
    for raw in ("qa-heartbeat", QA_FACTS.run_id, "x-amz", "akid", "credential", "signature", "policy", link.key,
                *link.fields.values()):
        assert raw.lower() not in proc.stdout.lower(), raw
    assert not list(tmpdir.iterdir())
    return proc.stdout


def test_run_cli_json_report_is_redacted_and_deterministic(tmp_path):
    reports = [json.loads(run_report("json", tmp_path)) for _ in range(2)]
    for report in reports:
        assert report["recommendation"] == "go"
        assert report["cases"] == [
            {"case": case, "runner": runner, "passed": True, "parity": True, "trials": [{"match": True, "differing": []}] * 2}
            for case in ("finite", "untrusted-revision") for runner in CLOUD_RUNNERS
        ]
        assert [row["runner"] for row in report["agent_facing"]] == [v.runner for v in VARIANTS]
        for row in report["agent_facing"]:
            assert row["candidate_startup_actions"] == 1 < row["baseline_startup_actions"]
            assert row["candidate_startup_bytes"] < row["baseline_startup_bytes"]
        assert [row["variant"] for row in report["delivery"]] == [v.name for v in VARIANTS]
        heartbeat = report["capabilities"]["heartbeat"]
        assert heartbeat["status"] == "not-equivalent"
        assert [(c["control"], c["passed"]) for c in heartbeat["controls"]] == [
            ("matched", True), ("helper-loss", True), ("delivery-loss", True),
        ]
        assert heartbeat["arms"] == [
            {"variant": "claude-heartbeat", "arm": "baseline", "covered": list(HEARTBEAT_CAPABILITIES), "missing": [],
             "result_delivered": True},
            {"variant": "claude-heartbeat", "arm": "candidate", "covered": [], "missing": list(HEARTBEAT_CAPABILITIES),
             "result_delivered": True},
        ]
        assert [row["heartbeat"] for row in heartbeat["variants"]] == ["offered", "omitted-for-size", "not-offered"]
        for row in report["delivery"]:
            assert len(row["modes"]) == 4
            for mode in row["modes"]:
                assert mode["total_bytes"] == mode["prompt_bytes"] + mode["staged_bytes"]
        timing = report.pop("timing")
        assert timing["baseline"]["n"] == timing["candidate"]["n"] == 8
        assert report["risks"] == [asdict(risk) for risk in RISKS]
    assert reports[0] == reports[1]


def test_run_cli_text_format_passes_hygiene(tmp_path):
    spaced = tmp_path / "tmp with space"
    spaced.mkdir()
    outputs = [run_report("text", spaced).splitlines() for _ in range(2)]
    lines = outputs[0]
    assert "recommendation: go" in lines
    assert "capability: heartbeat status=not-equivalent" in lines
    assert sum(line.startswith("capability_control: ") and "passed=True" in line for line in lines) == 3
    assert any(line.startswith("capability_arm: ") and "arm=candidate covered=none" in line
               and "result_delivered=True" in line for line in lines)
    assert sum(line.startswith("case: ") for line in lines) == 4
    assert sum(line.startswith("trial: ") for line in lines) == 8
    assert sum(line.startswith("timing: ") and "n=8" in line for line in lines) == 2
    assert sum(line.startswith("risk: ") for line in lines) == len(RISKS)
    assert any("candidate_startup_actions=1" in line for line in lines)
    assert any("total_bytes=" in line for line in lines)
    first, second = [[line for line in output if not line.startswith("timing: ")] for output in outputs]
    assert first == second


@pytest.fixture
def finite_trial(monkeypatch):
    arm = ArmResult(True, MISSING, FULL, 1, None, stages=match_stages(), startup_seconds=(0.5,))
    row = CaseParity("finite", "claude-cloud", arm, arm, ())
    monkeypatch.setattr(rehearsal, "measure_sizes", lambda runners: ())
    monkeypatch.setattr(rehearsal, "compare_case", lambda case, runner: row)
    monkeypatch.setattr(rehearsal, "measure_heartbeat", lambda runners: {
        "status": "untested", "arms": [], "controls": [], "variants": []})
    return row


@pytest.mark.parametrize("failed", [0, 1])
def test_run_exits_1_on_parity_failure_in_any_trial(monkeypatch, capsys, finite_trial, failed):
    candidate = replace(finite_trial.candidate, launches=2, setup_line="unexpected /tmp/detail pid 4242")
    diffs = _parity_diffs(finite_trial.baseline, candidate, case=CASES["finite"])
    rows = [finite_trial, finite_trial]
    rows[failed] = replace(finite_trial, candidate=candidate, diffs=(*diffs, "unrecognized detail: hidden"))
    monkeypatch.setattr(rehearsal, "compare_case", lambda case, runner: rows.pop(0))
    assert main(["run", "--trials", "2", "--cases", "finite", "--runners", "claude-cloud"]) == 1
    out = capsys.readouterr().out
    assert rehearsal.validate_report_hygiene(out) == ()
    assert all(s not in out for s in ("baseline=1", "candidate=2", "unexpected", "unrecognized", "hidden", MISSING))
    report = json.loads(out)
    assert report["recommendation"] == "no-go"
    case, = report["cases"]
    assert not case["passed"] and not case["parity"]
    assert case["trials"][1 - failed] == {"match": True, "differing": []}
    failure = case["trials"][failed]
    assert not failure["match"]
    assert set(failure["differing"]) == {"launches", "candidate.launches", "setup_line", "other"}


@pytest.mark.parametrize("fmt", ["json", "text"])
@pytest.mark.parametrize("category,sample", LEAK_SAMPLES)
def test_run_exits_2_and_prints_nothing_when_report_would_leak(monkeypatch, capsys, finite_trial, fmt, category, sample):
    monkeypatch.setattr(rehearsal, "_SIZE_NOTE", sample)
    assert main(["run", "--format", fmt, "--cases", "finite", "--runners", "claude-cloud"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"report withheld: hygiene {category}\n"


@pytest.mark.parametrize("fmt", ["json", "text"])
@pytest.mark.parametrize("leak,category", [
    ("qa-heartbeat 1 qa-run-7 1 1", "payload"), ("x-amz-signature=0f0f", "secret"), ("AKIDREHEARSAL", "secret"),
])
def test_run_withholds_capability_rows_that_carry_payloads_or_signing_data(
    monkeypatch, capsys, finite_trial, fmt, leak, category,
):
    monkeypatch.setattr(rehearsal, "measure_heartbeat", lambda runners: {
        "status": "not-equivalent", "variants": [], "controls": [],
        "arms": [{"variant": "claude-heartbeat", "arm": "baseline", "covered": [leak], "missing": [],
                  "result_delivered": True}],
    })
    assert main(["run", "--format", fmt, "--cases", "finite", "--runners", "claude-cloud"]) == 2
    assert capsys.readouterr() == ("", f"report withheld: hygiene {category}\n")


def test_run_withholds_even_a_no_go_report(monkeypatch, capsys, finite_trial):
    failure = replace(finite_trial, diffs=("untrusted: setup ran",))
    monkeypatch.setattr(rehearsal, "compare_case", lambda case, runner: failure)
    monkeypatch.setattr(rehearsal, "_SIZE_NOTE", "pid 42 /tmp/detail")
    assert main(["run", "--cases", "finite", "--runners", "claude-cloud"]) == 2
    assert capsys.readouterr() == ("", "report withheld: hygiene path, pid\n")


def test_recommendation_doc_covers_every_case_risk_and_measured_shape():
    doc = (SCRIPT.parents[1] / "docs/architecture/qa-startup-rehearsal.md").read_text()
    assert "**Recommendation: no-go for a live integration now.**" in doc
    assert "://" not in doc
    controls = [name for name, _, _ in rehearsal._HEARTBEAT_CONTROLS]
    for name in (*CASES, *(risk.id for risk in RISKS), *(v.name for v in VARIANTS), *HEARTBEAT_CAPABILITIES, *controls):
        assert f"`{name}`" in doc, name

    claude = measure_sizes(("claude-cloud",))[0]
    assert f"| Startup actions (fenced blocks) | {claude.baseline_startup_actions} | {claude.candidate_startup_actions} |" in doc
    assert f"The Claude launch cap is {claude.launch_cap:,} bytes." in doc
    for mode in claude.delivery:
        assert f"| `{mode.mode}`" in doc, mode.mode


def test_recommendation_doc_reads_the_measured_base_report_in_its_own_format():
    doc = (SCRIPT.parents[1] / "docs/architecture/qa-startup-rehearsal.md").read_text()
    measured = doc.split("## Measured report", 1)[1].split("\n## ", 1)[0]
    assert "no `passed` field" in measured and "`parity: true` on every" in measured
    assert "`parity` is false" not in measured
    assert "`divergences`" in measured
    output = doc.split("## Running it", 1)[1].split("\n## ", 1)[0]
    assert "`passed`" in output and "`parity`" in output
