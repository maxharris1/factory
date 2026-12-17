import fcntl
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest

from lib.qa_exploration import HANDOVER_MARGIN_MINUTES
from lib.qa_storage import STARTUP_PHASES, STARTUP_RECEIPT_CAP
from scripts.qa_startup_rehearsal import (
    BOOT_WAIT_SECONDS, FakeUploadCollector, ObservedReceipt, StageCheck, StartupOutcome,
    StartupSpec, compare_stages, main, run_candidate_startup,
)
from tests.procs import alive as running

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


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def answers(port):
    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5):
            return True
    except OSError:
        return False


def server_boot(port, *, before_exec=""):
    return f"echo $$ >> count; {before_exec}exec {shlex.quote(sys.executable)} -m http.server {port} --bind 127.0.0.1"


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


def budget_deadline(seconds):
    return time.time() + HANDOVER_MARGIN_MINUTES * 60 + seconds


def write_spec(tmp_path, revision, urls, **changes):
    path = tmp_path / "spec.json"
    spec = dict(clone_dir=str(tmp_path / "clone"), worktree_dir=str(tmp_path / "worktree"),
                startup_dir=str(tmp_path / "startup"), run_id="run", lane_no=1, attempt=1, receipt_urls=urls,
                deadline_epoch=2_000_000_000, commit=revision,
                lane=dict(boot="true", base_url=f"http://127.0.0.1:{free_port()}", doctor=["true"]))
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


def boot_spec(tmp_path, collector_or_urls, target, **lane):
    urls = collector_or_urls if isinstance(collector_or_urls, dict) else collector_or_urls.urls()
    return StartupSpec.load(write_spec(tmp_path, target, urls, lane=lane))


def lines(path):
    return path.read_text().splitlines() if path.exists() else []


def test_long_running_boot_is_ready_and_owned(tmp_path):
    target, port = make_repo(tmp_path), free_port()
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot=server_boot(port),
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
    target, port = make_repo(tmp_path), free_port()
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = boot_spec(tmp_path, collector, target, boot=server_boot(port), base_url=f"http://127.0.0.1:{port}")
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
            spec = boot_spec(tmp_path, collector, target, boot="touch booted; " + server_boot(port),
                             base_url=f"http://127.0.0.1:{port}")
            result = run_candidate_startup(spec)
            assert (result.status, result.failure_class, result.stage) == ("BLOCKED", "setup", "boot")
            assert "did not start" in result.detail and "boot" not in result.posted
            assert not (spec.worktree_dir / "booted").exists()
            assert not (spec.startup_dir / "owner").exists()
            assert "boot" not in [r.phase for r in collector.observed()]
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
go, port = Path(sys.argv[1]), int(sys.argv[2])
while not go.exists():
    time.sleep(0.02)
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", port))
listener.listen(1)
conn, _ = listener.accept()
conn.recv(65536)
listener.close()
conn.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\nok")
Path(sys.argv[3]).touch()
conn.close()
"""

_SILENT = "import socket, sys, time; s = socket.socket(); s.bind((sys.argv[1], int(sys.argv[2]))); s.listen(); time.sleep(60)"


def test_answer_from_a_foreign_process_is_not_owned_even_when_boot_listens_on_the_port(tmp_path):
    target, port = make_repo(tmp_path), free_port()
    (tmp_path / "foreign.py").write_text(_FOREIGN)
    go, served = tmp_path / "go", tmp_path / "served"
    foreign = subprocess.Popen([sys.executable, tmp_path / "foreign.py", go, str(port), served])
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
    target, port = make_repo(tmp_path), free_port()
    with socket.socket(socket.AF_INET6) as stranger:
        try:
            stranger.bind(("::1", port))
        except OSError:
            pytest.skip("no IPv6 loopback here")
        stranger.listen()
        spec = boot_spec(tmp_path, {}, target, boot=server_boot(port), base_url=f"http://127.0.0.1:{port}/")
        result = run_candidate_startup(spec)
    assert result.status == "READY" and result.reached == ("checkout", "boot", "ready", "doctor"), result


_TRUNCATED = """\
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1])))
s.listen(8)
while True:
    c, _ = s.accept()
    c.recv(65536)
    c.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: %d\\r\\n\\r\\n" % int(sys.argv[2]) + b"x" * int(sys.argv[3]))
    c.close()
"""


@pytest.mark.parametrize("sent, ready", [(0, False), (64, True)])
def test_default_health_check_needs_the_whole_declared_body(tmp_path, sent, ready):
    target, port = make_repo(tmp_path), free_port()
    (tmp_path / "lane.py").write_text(_TRUNCATED)
    boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {port} 64 {sent}"
    spec = StartupSpec.load(write_spec(tmp_path, target, {}, deadline_epoch=budget_deadline(3),
                                       lane=dict(boot=boot, doctor=[], base_url=f"http://127.0.0.1:{port}/")))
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
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1])))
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
    target, port = make_repo(tmp_path), free_port()
    (tmp_path / "lane.py").write_text(_CANNED)
    boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {port} {response.hex()}"
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(3),
                                           lane=dict(boot=boot, doctor=[], base_url=f"http://127.0.0.1:{port}/")))
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    assert (result.status == "READY") is ready, result
    assert ("ready" in accepted, "doctor-passed" in accepted) == (ready, ready)


_RETRIED = """\
import socket, sys, threading, time
from pathlib import Path
port, retried, gap = int(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port))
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
    target, port = make_repo(tmp_path), free_port()
    (tmp_path / "lane.py").write_text(_RETRIED)
    retried = tmp_path / "worktree" / "retried"
    boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {port} {retried} {gap}"
    started = time.time()
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(2),
                                           lane=dict(boot=boot, doctor=[], recover="touch retried",
                                                     base_url=f"http://127.0.0.1:{port}/")))
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    elapsed = time.time() - started
    assert retried.exists() and result.recovery_attempts == 1, result
    assert (result.status == "READY") is ready and accepted.count("doctor-failed") == 1, result
    assert ("doctor-passed" in accepted) is ready
    if not ready:
        assert result.stage == "doctor" and elapsed < 4, (elapsed, result)


def test_default_doctor_needs_a_whole_chunked_body_after_a_whole_ready_answer(tmp_path):
    target, port = make_repo(tmp_path), free_port()
    (tmp_path / "lane.py").write_text(_CANNED)
    whole = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    cut = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhe"
    boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {port} {whole.hex()} {cut.hex()}"
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(3),
                                           lane=dict(boot=boot, doctor=[], recover="true",
                                                     base_url=f"http://127.0.0.1:{port}/")))
        result = run_candidate_startup(spec)
        accepted = [r.phase for r in collector.observed() if r.accepted]
    assert (result.status, result.stage, result.recovery_attempts) == ("BLOCKED", "doctor", 1), result
    assert "ready" in accepted and "doctor-passed" not in accepted


_SLOW_DOCTOR = """\
import socket, sys, threading, time
port = int(sys.argv[1])
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port))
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
    target, port = make_repo(tmp_path), free_port()
    if slow == "probe":
        (tmp_path / "lane.py").write_text(_SLOW_DOCTOR)
        boot = f"echo $$ >> count; exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {port}"
    else:
        boot = server_boot(port, before_exec="trap '' TERM; ")
    spec = boot_spec(tmp_path, {}, target, boot=boot, base_url=f"http://127.0.0.1:{port}")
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
    target, port = make_repo(tmp_path), free_port()
    (tmp_path / "lane.py").write_text(_SLOW_DOCTOR)
    retried = tmp_path / "worktree" / "retried"
    boot = f"exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {port}"
    started = time.time()
    with FakeUploadCollector("run", 1, 1, target) as collector:
        spec = StartupSpec.load(write_spec(tmp_path, target, collector.urls(), deadline_epoch=budget_deadline(2),
                                           lane=dict(boot=boot, doctor=[], recover="echo x >> retried",
                                                     base_url=f"http://127.0.0.1:{port}/")))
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
def start_cli(path):
    proc = subprocess.Popen([sys.executable, SCRIPT, "startup", "--spec", path],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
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
    target, port = make_repo(tmp_path), free_port()
    group = "echo $$ > leader; sleep 30 & echo $! > child; wait"
    lane = dict(boot=group) if stage == "ready" else dict(
        boot=server_boot(port), base_url=f"http://127.0.0.1:{port}", doctor=[group],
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
            cli = stack.enter_context(start_cli(path))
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


def stop_test_groups(tree):
    for pid in lines(tree / "leader") + lines(tree / "count"):
        if running(int(pid)):
            os.killpg(int(pid), signal.SIGKILL)


def test_overlapping_startups_serialize_and_launch_once(tmp_path):
    target, port = make_repo(tmp_path), free_port()
    tree = tmp_path / "worktree"
    boot = server_boot(port, before_exec="until test -e go; do sleep 0.05; done; ")
    path = write_spec(tmp_path, target, {}, lane=dict(boot=boot, base_url=f"http://127.0.0.1:{port}"))
    with ExitStack() as stack:
        stack.callback(stop_test_groups, tree)
        procs = [stack.enter_context(start_cli(path)) for _ in range(2)]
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
