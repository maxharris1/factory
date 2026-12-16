import json
import subprocess
import sys
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from lib.qa_storage import STARTUP_PHASES, STARTUP_RECEIPT_CAP
from scripts.qa_startup_rehearsal import FakeUploadCollector, StartupSpec, run_candidate_startup

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/qa_startup_rehearsal.py"
MISSING = "a" * 40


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


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", path, "-c", "user.name=QA", "-c", "user.email=qa@example.test", *args], text=True,
    ).strip()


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
    git(origin, "add", "version")
    git(origin, "commit", "-m", "target")
    target = git(origin, "rev-parse", "HEAD")
    git(origin, "commit", "--allow-empty", "-m", "later")
    return target


def write_spec(tmp_path, revision, urls, **changes):
    path = tmp_path / "spec.json"
    spec = dict(clone_dir=str(tmp_path / "clone"), worktree_dir=str(tmp_path / "worktree"),
                startup_dir=str(tmp_path / "startup"), lane=dict(boot="true", base_url="http://localhost"),
                run_id="run", lane_no=1, attempt=1, receipt_urls=urls, deadline_epoch=2_000_000_000, commit=revision)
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
            assert result.reached == ("checkout",) and result.posted == ("checkout-start", "checkout")
            assert git(spec.worktree_dir, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").splitlines() == [target, "HEAD"]
            assert (spec.worktree_dir / "version").read_text() == "target"
            assert git(spec.clone_dir, "rev-parse", "HEAD") == base
            assert json.loads((spec.startup_dir / "checkout.json").read_bytes())["commit"] == target
        assert [r.phase for r in collector.observed() if r.accepted] == ["checkout-start", "checkout"] * 2


def test_checkout_missing_revision_is_blocked_setup(tmp_path):
    make_repo(tmp_path)
    with FakeUploadCollector("run", 1, 1, MISSING) as collector:
        result = run_candidate_startup(StartupSpec.load(write_spec(tmp_path, MISSING, collector.urls())))
        assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "checkout")
        assert result.reached == () and result.posted == ("checkout-start",)
        assert [r.phase for r in collector.observed()] == ["checkout-start"]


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
        assert result.status == "READY" and result.posted == ("checkout-start",)
        start, end = collector.observed()
        assert start.accepted and end.dropped and not end.accepted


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
