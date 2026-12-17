from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from email import policy
from email.parser import BytesParser
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Lock, Thread, current_thread, main_thread
from types import MappingProxyType
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.brief.qa import BOOT_WAIT_SECONDS
from lib.factory_md import QaLane
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES
from lib.qa_storage import STARTUP_PHASES, STARTUP_RECEIPT_CAP, check_id

HANDOVER_RESERVE_SECONDS = HANDOVER_MARGIN_MINUTES * 60


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


@dataclass(frozen=True)
class StartupSpec:
    clone_dir: Path
    commit: str
    worktree_dir: Path
    startup_dir: Path
    lane: QaLane
    run_id: str
    lane_no: int
    attempt: int
    receipt_urls: Mapping[str, str]
    deadline_epoch: float

    def __post_init__(self):
        if not isinstance(self.commit, str) or not re.fullmatch("[0-9a-f]{40}", self.commit):
            raise ValueError("commit must be a full lowercase SHA")
        check_id(self.run_id, "run_id")
        if any(type(n) is not int or n < 1 for n in (self.lane_no, self.attempt)):
            raise ValueError("lane_no and attempt must be positive integers")
        deadline = self.deadline_epoch
        if type(deadline) not in (int, float) or not 0 < deadline <= sys.float_info.max:
            raise ValueError("deadline_epoch must be finite and positive")
        if not isinstance(self.receipt_urls, Mapping) or any(
            k not in STARTUP_PHASES or not isinstance(v, str) for k, v in self.receipt_urls.items()
        ):
            raise ValueError("invalid receipt_urls")
        object.__setattr__(self, "receipt_urls", MappingProxyType(dict(self.receipt_urls)))

    @classmethod
    def load(cls, path: Path) -> StartupSpec:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("lane"), dict):
            raise ValueError("expected a startup spec with a lane")
        for key in ("clone_dir", "worktree_dir", "startup_dir"):
            if not _text(data.get(key)):
                raise ValueError(f"invalid {key}")
            data[key] = Path(data[key])
        lane = data["lane"]
        doctor = lane.pop("doctor", [])
        if not isinstance(doctor, list) or not all(map(_text, doctor)):
            raise ValueError("invalid lane.doctor")
        if not _text(lane.get("boot")) or (lane.get("recover") is not None and not _text(lane["recover"])):
            raise ValueError("invalid lane command")
        if not _text(lane.get("base_url")) or not re.fullmatch(r"https?://\S+", lane["base_url"]):
            raise ValueError("invalid lane.base_url")
        try:
            data["lane"] = QaLane(**lane, doctor=tuple(doctor))
            return cls(**data)
        except TypeError as exc:
            raise ValueError("invalid startup spec fields") from exc


@dataclass(frozen=True)
class StartupOutcome:
    status: Literal["READY", "BLOCKED"]
    failure_class: Literal["setup"] | None
    stage: str
    reached: tuple[str, ...] = ()
    boot_seconds: float = 0.0
    reused: bool = False
    recovery_attempts: int = 0
    posted: tuple[str, ...] = ()
    detail: str = ""
    instance_reused: bool = False
    doctor_failed: bool = False

    def __post_init__(self):
        if (self.status, self.failure_class) not in (("BLOCKED", "setup"), ("READY", None)):
            raise ValueError("only blocked startups have a failure class, which must be setup")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ObservedReceipt:
    phase: str
    payload: dict[str, Any] | None
    size: int
    accepted: bool
    dropped: bool = False


@dataclass(frozen=True)
class StageCheck:
    stage: Literal["checkout", "boot", "ready", "doctor"]
    actual: str
    observed: str
    verdict: Literal["match", "unobserved", "false_success"]


def compare_stages(outcome: StartupOutcome, observed: Sequence[ObservedReceipt]) -> tuple[StageCheck, ...]:
    accepted = {receipt.phase for receipt in observed if receipt.accepted}
    checks = []
    for stage in ("checkout", "boot", "ready", "doctor"):
        if stage == "doctor":
            actual = "passed" if stage in outcome.reached else "failed" if outcome.doctor_failed else "none"
            seen = "passed" if "doctor-passed" in accepted else "failed" if "doctor-failed" in accepted else "none"
        else:
            actual = "ok" if stage in outcome.reached else "none"
            seen = "ok" if stage in accepted else "none"
        if actual == seen:
            verdict = "match"
        elif actual == "none" or seen == "passed":
            verdict = "false_success"
        else:
            verdict = "unobserved"
        checks.append(StageCheck(stage, actual, seen, verdict))
    return tuple(checks)


def _file_part(handler: BaseHTTPRequestHandler) -> bytes:
    length = int(handler.headers.get("Content-Length", "0"))
    if not 0 < length <= STARTUP_RECEIPT_CAP + 16384:
        return b""
    header = f'Content-Type: {handler.headers.get("Content-Type")}\r\n\r\n'.encode()
    message = BytesParser(policy=policy.default).parsebytes(header + handler.rfile.read(length))
    if message.get_content_type() != "multipart/form-data" or message.defects:
        return b""
    files = [
        p for p in message.iter_parts()
        if p.get_content_disposition() == "form-data" and p.get_param("name", header="content-disposition") == "file"
    ]
    if len(files) != 1 or files[0].is_multipart() or "Content-Transfer-Encoding" in files[0]:
        return b""
    return files[0].get_payload(decode=True)


class FakeUploadCollector:
    def __init__(self, run_id, lane_no, attempt, commit, *, drop=()):
        self._identity = dict(schema=1, run_id=run_id, lane=lane_no, attempt=attempt, commit=commit)
        self._drop = frozenset(drop)
        self._lock = Lock()
        self._observed: list[ObservedReceipt] = []

    def __enter__(self):
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                phase = self.path.removeprefix("/receipt/")
                if phase not in STARTUP_PHASES:
                    status = 404
                else:
                    try:
                        data = _file_part(self)
                    except ValueError:
                        data = b""
                    status = collector._record(phase, data)
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = Thread(target=self._server.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def urls(self) -> dict[str, str]:
        root = f"http://127.0.0.1:{self._server.server_port}/receipt/"
        return {phase: root + phase for phase in STARTUP_PHASES}

    def observed(self) -> tuple[ObservedReceipt, ...]:
        with self._lock:
            return tuple(self._observed)

    def _record(self, phase: str, data: bytes) -> int:
        step, outcome = {"doctor-failed": ("doctor", "failed"), "doctor-passed": ("doctor", "passed")}.get(
            phase, (phase, "ok")
        )
        expected = dict(self._identity, phase=step, outcome=outcome)
        payload = None
        if 0 < len(data) <= STARTUP_RECEIPT_CAP:
            try:
                parsed = json.loads(
                    data.decode(), object_pairs_hook=lambda pairs: dict(pairs) if len(pairs) == len(expected) else None,
                )
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                pass
        dropped = phase in self._drop
        accepted = not dropped and payload == expected and all(
            type(payload[k]) is int for k in ("schema", "lane", "attempt")
        )
        with self._lock:
            self._observed.append(ObservedReceipt(phase, payload, len(data), accepted, dropped))
        return 503 if dropped else 204 if accepted else 400


def _post_receipt(spec: StartupSpec, phase: str) -> bool:
    step, _, outcome = phase.partition("doctor-")
    payload = dict(schema=1, run_id=spec.run_id, lane=spec.lane_no, attempt=spec.attempt,
                   commit=spec.commit, phase="doctor" if outcome else step, outcome=outcome or "ok")
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode()
    if len(data) > STARTUP_RECEIPT_CAP:
        return False
    try:
        (spec.startup_dir / f"{phase}.json").write_bytes(data)
        url = spec.receipt_urls.get(phase, "")
        if not url.startswith(("http://", "https://")):
            return False
        boundary = "qa-startup-receipt"
        header = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{phase}.json"\r\n'
                  'Content-Type: application/json\r\n\r\n')
        body = header.encode() + data + f"\r\n--{boundary}--\r\n".encode()
        request = Request(url, body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        timeout = _budget(spec)
        if timeout <= 0:
            return False
        with urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (OSError, HTTPException, ValueError):
        return False


def _checkout(run: _Run) -> bool:
    spec = run.spec

    def _git(path: Path, *args: str) -> str:
        _require_budget(spec)
        result = _command(run, ["git", *args], cwd=path)
        result.check_returncode()
        return result.stdout.strip()

    clone, tree, sha = spec.clone_dir.resolve(), spec.worktree_dir.resolve(), spec.commit
    if Path(_git(clone, "rev-parse", "--show-toplevel")) != clone or clone == tree:
        raise ValueError("expected separate clone and worktree roots")
    try:
        _git(clone, "cat-file", "-e", f"{sha}^{{commit}}")
    except subprocess.CalledProcessError:
        _git(clone, "fetch", "origin", sha)
        _git(clone, "cat-file", "-e", f"{sha}^{{commit}}")

    reused = False
    if tree.exists():
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if Path(_git(tree, "rev-parse", "--show-toplevel")) != tree or _git(tree, *common) != _git(clone, *common):
            raise ValueError("worktree path belongs to another repository")
        reused = _git(tree, "rev-parse", "HEAD") == sha and _git(tree, "branch", "--show-current") == ""
        if not reused:
            _git(tree, "checkout", "--detach", sha)
    else:
        _git(clone, "worktree", "add", "--detach", str(tree), sha)
    if _git(tree, "rev-parse", "HEAD") != sha:
        raise ValueError("worktree HEAD differs from requested commit")
    return reused


class _Blocked(Exception):
    def __init__(self, stage: str, detail: str):
        super().__init__(detail)
        self.stage, self.detail = stage, detail


class _Terminated(_Blocked):
    def __init__(self, stage: str):
        super().__init__(stage, "received SIGTERM")


@dataclass
class _Run:
    spec: StartupSpec
    posted: list[str] = field(default_factory=list)
    reached: list[str] = field(default_factory=list)
    boot_seconds: float = 0.0
    reused: bool = False
    instance_reused: bool = False
    recovery_attempts: int = 0
    doctor_failed: bool = False
    current_stage: str = "reserve"
    boot_proc: subprocess.Popen | None = None
    cmd_proc: subprocess.Popen | None = None
    deferring: bool = False
    terminated: bool = False

    @property
    def identity(self) -> str:
        spec = self.spec
        return f"{spec.run_id} {spec.lane_no} {spec.attempt} {spec.commit}"

    @contextmanager
    def defer_sigterm(self):
        self.deferring = True
        try:
            yield
        finally:
            self.deferring = False
        if self.terminated:
            raise _Terminated(self.current_stage)

    def post(self, phase: str) -> None:
        if _post_receipt(self.spec, phase):
            self.posted.append(phase)

    def reach(self, stage: str) -> None:
        if stage not in self.reached:
            self.reached.append(stage)


def _tail(text: str) -> str:
    return " / ".join(line.strip() for line in text.splitlines()[-5:] if line.strip())


def _cutoff(spec: StartupSpec) -> float:
    return spec.deadline_epoch - HANDOVER_RESERVE_SECONDS


def _remaining(spec: StartupSpec) -> float:
    return min(BOOT_WAIT_SECONDS, max(0.0, _cutoff(spec) - time.time()))


def _require_budget(spec: StartupSpec) -> None:
    if _remaining(spec) <= 0:
        raise _Blocked("reserve", "no startup time left before handover")


def _in_time(spec: StartupSpec, step: str, failure: str) -> None:
    if _remaining(spec) <= 0:
        raise _Blocked("doctor", f"the handover cutoff passed before {step}: {failure}")


@contextmanager
def _startup_lock(spec: StartupSpec):
    _require_budget(spec)
    spec.startup_dir.mkdir(parents=True, exist_ok=True)
    with (spec.startup_dir / "startup.lock").open("a") as lock:
        while True:
            _require_budget(spec)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.05, _remaining(spec)))
        _require_budget(spec)
        yield


@contextmanager
def _sigterm_guard(run: _Run):
    if current_thread() is not main_thread():
        yield
        return

    def terminate(signum, frame):
        if not run.terminated:
            run.terminated = True
            if not run.deferring:
                raise _Terminated(run.current_stage)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _proc_addr(text: str) -> tuple[str, int]:
    host, _, port = text.partition(":")
    raw = bytes.fromhex(host)
    packed = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    ip = ip_address(packed)
    return str(getattr(ip, "ipv4_mapped", None) or ip), int(port, 16)


def _norm(addr: tuple) -> tuple[str, int]:
    ip = ip_address(addr[0])
    return str(getattr(ip, "ipv4_mapped", None) or ip), addr[1]


def _serving_pids(local: tuple[str, int], remote: tuple[str, int], budget: float) -> set[int]:
    """Pids holding the server end of the connection from `local` to `remote`."""
    if not Path("/proc/net/tcp").exists():
        try:
            out = subprocess.run(["lsof", "-nP", f"-iTCP:{remote[1]}", "-sTCP:ESTABLISHED", "-Fpn"],
                                 capture_output=True, text=True, timeout=budget).stdout
        except (OSError, subprocess.TimeoutExpired):
            return set()
        pids, pid = set(), 0
        for line in out.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and "->" in line:
                ends = [e.rpartition(":") for e in line[1:].split("->")]
                if [(_norm((h.strip("[]"), int(p)))) for h, _, p in ends] == [remote, local]:
                    pids.add(pid)
        return pids
    inodes = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        try:
            rows = table.read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if cols[9] != "0" and (_proc_addr(cols[1]), _proc_addr(cols[2])) == (remote, local):
                inodes.add(f"socket:[{cols[9]}]")
    pids = set()
    for proc in Path("/proc").iterdir() if inodes else ():
        if proc.name.isdigit():
            try:
                if any(os.readlink(fd) in inodes for fd in (proc / "fd").iterdir()):
                    pids.add(int(proc.name))
            except OSError:
                continue
    return pids


_STATUS = re.compile(rb"HTTP/[0-9]+\.[0-9]+ ([1-5][0-9][0-9])(?: |$)")
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]+)[ \t]*(?:;.*)?")


def _chunks_whole(data: bytes, pos: int) -> bool:
    """Whether `data[pos:]` holds every chunk, the terminating chunk and the trailer section."""
    size = None
    while size != 0:
        end = data.find(b"\n", pos)
        match = _CHUNK_SIZE.fullmatch(data[pos:end].removesuffix(b"\r")) if end >= 0 else None
        if match is None:
            return False
        size, pos = int(match.group(1), 16), end + 1
        if size:
            if data[pos + size:pos + size + 2] != b"\r\n":
                return False
            pos += size + 2
    while True:
        end = data.find(b"\n", pos)
        if end < 0:
            return False
        if not data[pos:end].removesuffix(b"\r"):
            return True
        pos = end + 1


def _whole(data: bytes, closed: bool) -> bool:
    """Whether `data` holds complete headers and a complete final HTTP response."""
    pos = 0
    while True:
        status, length, encoded, chunked = b"", None, False, False
        while True:
            end = data.find(b"\n", pos)
            if end < 0:
                return False
            line, pos = data[pos:end].removesuffix(b"\r"), end + 1
            if not status:
                match = _STATUS.match(line)
                if match is None:
                    return False
                status = match.group(1)
            elif not line:
                break
            elif not status.startswith(b"1"):
                name, _, value = line.partition(b":")
                name, value = name.strip().lower(), value.strip()
                if name == b"content-length":
                    if not value.isdigit() or length not in (None, int(value)):
                        return False
                    length = int(value)
                elif name == b"transfer-encoding":
                    if not value:
                        return False
                    encoded, chunked = True, value.lower().rpartition(b",")[2].strip() == b"chunked"
        if not status.startswith(b"1"):
            break
    if status in (b"204", b"304"):
        return True
    if chunked:
        return _chunks_whole(data, pos)
    return len(data) - pos >= length if length is not None and not encoded else closed


def _probe(url: str, budget: float, attribute: bool = False) -> tuple[bool, set[int]]:
    """Whether `url` sends a whole response within `budget` seconds, and, if `attribute`, the pids serving it."""
    if budget <= 0:
        return False, set()
    deadline = time.monotonic() + budget
    parts = urlsplit(url)
    https = parts.scheme == "https"
    try:
        sock = socket.create_connection((parts.hostname, parts.port or (443 if https else 80)), timeout=budget)
    except (OSError, ValueError):
        return False, set()
    pids: set[int] = set()
    try:
        if attribute:
            local, remote = _norm(sock.getsockname()), _norm(sock.getpeername())
            while not pids and time.monotonic() < deadline:
                pids = _serving_pids(local, remote, deadline - time.monotonic())
                if not pids:
                    time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        left = deadline - time.monotonic()
        if left <= 0:
            return False, set()
        sock.settimeout(left)
        if https:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        sock.sendall(f"GET {target} HTTP/1.1\r\nHost: {parts.netloc}\r\nConnection: close\r\n\r\n".encode())
        data = b""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return False, set()
            sock.settimeout(left)
            chunk = sock.recv(65536)
            data += chunk
            if _whole(data, not chunk):
                return True, pids
            if not chunk:
                return False, set()
    except (OSError, ValueError):
        return False, set()
    finally:
        sock.close()


def _budget(spec: StartupSpec) -> float:
    return min(5.0, _remaining(spec))


def _answers(spec: StartupSpec) -> bool:
    return _probe(spec.lane.base_url, _budget(spec))[0]


def _started(pgid: int, pid: int) -> bool:
    while pid > 1:
        try:
            if pid == pgid or os.getpgid(pid) == pgid:
                return True
            pid = int(subprocess.check_output(["ps", "-o", "ppid=", "-p", str(pid)], text=True))
        except (OSError, ValueError, subprocess.CalledProcessError):
            return False
    return False


def _stop(pgid: int) -> None:
    if pgid <= 1:
        return
    for sig in (signal.SIGTERM, 0, 0, 0, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig != signal.SIGKILL:
            time.sleep(0.2)


def _stop_child(proc: subprocess.Popen) -> None:
    _stop(proc.pid)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2)


def _stop_boot(run: _Run) -> None:
    proc = run.boot_proc
    if proc is None:
        return
    _stop_child(proc)
    run.boot_proc = None
    owner = run.spec.startup_dir / "owner"
    if owner.exists() and owner.read_text().splitlines() == [run.identity, str(proc.pid)]:
        owner.unlink()


def _command(run: _Run, args: list[str], *, cwd: Path) -> subprocess.CompletedProcess:
    with run.defer_sigterm():
        proc = run.cmd_proc = subprocess.Popen(
            args, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", start_new_session=True,
        )
    try:
        out, err = proc.communicate(timeout=_remaining(run.spec))
    except subprocess.TimeoutExpired:
        with run.defer_sigterm():
            _stop_child(proc)
            run.cmd_proc = None
        raise
    run.cmd_proc = None
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _sh(run: _Run, command: str) -> subprocess.CompletedProcess | None:
    if _remaining(run.spec) <= 0:
        return None
    try:
        return _command(run, ["sh", "-c", command], cwd=run.spec.worktree_dir)
    except subprocess.TimeoutExpired:
        return None


def _doctor(run: _Run) -> str | None:
    spec = run.spec
    if not spec.lane.doctor:
        return None if _answers(spec) else f"{spec.lane.base_url} did not answer"
    for command in spec.lane.doctor:
        proc = _sh(run, command)
        if proc is None:
            return f"{command}: timed out"
        if proc.returncode:
            return f"{command} exited {proc.returncode}: {_tail(proc.stdout + proc.stderr)}"
    return None


def _boot(run: _Run) -> None:
    run.current_stage = "boot"
    spec, lane = run.spec, run.spec.lane
    _require_budget(spec)
    parts = urlsplit(lane.base_url)
    loopback = parts.hostname in ("127.0.0.1", "localhost", "::1")
    owner = spec.startup_dir / "owner"

    def answer(pgid: int, budget: float) -> tuple[bool, bool]:
        answered, pids = _probe(lane.base_url, budget, attribute=loopback and parts.scheme == "http")
        if not loopback:
            return answered, answered
        return answered, answered and bool(pids) and all(_started(pgid, pid) for pid in pids)

    recorded = owner.read_text().splitlines() if owner.exists() else []
    if len(recorded) == 2 and recorded[0] == run.identity and recorded[1].isdigit():
        pgid = int(recorded[1])
        owned = answer(pgid, _budget(spec))[1]
        if owned and _doctor(run) is None:
            run.instance_reused, run.boot_seconds = True, 0.0
            return
        _require_budget(spec)
        with run.defer_sigterm():
            if run.boot_proc is not None and run.boot_proc.pid == pgid:
                _stop_boot(run)
            else:
                if owned and loopback:
                    _stop(pgid)
                owner.unlink()
    if loopback and _answers(spec):
        raise _Blocked("boot", f"something this lane did not start already answers at {lane.base_url}")

    unowned = (f"cannot tell which process answers https at {lane.base_url}; give the lane an http base_url"
               if parts.scheme == "https" else f"something this lane did not start answers at {lane.base_url}")
    started = time.monotonic()
    limit = min(time.time() + BOOT_WAIT_SECONDS, _cutoff(spec))
    log_path = spec.startup_dir / "boot.log"
    with log_path.open("wb") as log, run.defer_sigterm():
        _require_budget(spec)
        proc = run.boot_proc = subprocess.Popen(
            ["sh", "-c", lane.boot], cwd=spec.worktree_dir, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        run.reach("boot")
    run.current_stage = "ready"
    run.post("boot")

    def log_tail() -> str:
        return _tail(log_path.read_text(errors="replace"))

    while True:
        code = proc.poll()
        answered, owned = answer(proc.pid, min(5.0, limit - time.time()))
        if time.time() >= limit:
            raise _Blocked("ready", f"boot wait expired: {log_tail()}")
        if answered:
            if owned:
                break
            raise _Blocked("ready", unowned)
        if code == 0:
            break
        if code is not None:
            raise _Blocked("ready", f"the boot command failed: {log_tail()}")
        time.sleep(min(0.2, max(0.0, limit - time.time())))
    owner.write_text(f"{run.identity}\n{proc.pid}\n")
    run.instance_reused, run.boot_seconds = False, round(time.monotonic() - started, 3)
    run.reach("ready")
    run.post("ready")


def _health(run: _Run) -> None:
    spec = run.spec
    run.current_stage = "doctor"
    _require_budget(spec)
    failure = _doctor(run)
    if failure is not None:
        run.doctor_failed = True
        run.post("doctor-failed")
        _in_time(spec, "recovery", failure)
        run.recovery_attempts = 1
        if spec.lane.recover is None:
            _boot(run)
        else:
            _sh(run, spec.lane.recover)
        run.current_stage = "doctor"
        _in_time(spec, "the recheck", failure)
        failure = _doctor(run)
        if failure is not None:
            raise _Blocked("doctor", failure)
    _require_budget(spec)
    run.reach("doctor")
    run.post("doctor-passed")


def run_candidate_startup(spec: StartupSpec) -> StartupOutcome:
    run = _Run(spec)
    try:
        with _sigterm_guard(run), _startup_lock(spec):
            try:
                run.current_stage = "checkout"
                run.post("checkout-start")
                run.reused = _checkout(run)
                run.reach("checkout")
                run.post("checkout")
                _boot(run)
                _health(run)
            except _Terminated:
                if run.cmd_proc is not None:
                    _stop_child(run.cmd_proc)
                _stop_boot(run)
                raise
            except (_Blocked, OSError, ValueError, subprocess.SubprocessError):
                if run.current_stage == "ready":
                    with run.defer_sigterm():
                        _stop_boot(run)
                raise
        status, failure_class, stage, detail = "READY", None, "doctor", ""
    except _Blocked as exc:
        status, failure_class, stage, detail = "BLOCKED", "setup", exc.stage, exc.detail
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        status, failure_class, stage, detail = "BLOCKED", "setup", run.current_stage, str(exc)
    return StartupOutcome(status, failure_class, stage, tuple(run.reached), run.boot_seconds, run.reused,
                          run.recovery_attempts, tuple(run.posted), detail, run.instance_reused, run.doctor_failed)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["startup"])
    parser.add_argument("--spec", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        spec = StartupSpec.load(args.spec)
    except (ValueError, OSError) as exc:
        result = StartupOutcome("BLOCKED", "setup", "spec", detail=str(exc))
    else:
        result = run_candidate_startup(spec)
    print(json.dumps(result.to_dict()))
    if result.status == "BLOCKED":
        print(f"BLOCKED failure_class=setup stage={result.stage}: {result.detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
