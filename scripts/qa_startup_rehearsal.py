#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Lock, Thread, current_thread, main_thread
from types import MappingProxyType
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from lib.brief import render_qa_brief
from lib.brief.common import fenced
from lib.brief.qa import BOOT_WAIT_SECONDS, WORKTREE, LaneFacts, _heartbeat_setup, pack_ids
from lib.factory_md import QaLane, load_factory_md
from lib.load import load_yaml, split_front_matter
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES
from lib.qa_storage import (
    BUNDLE_NAME, HEARTBEAT_DIR, RESULT_NAME, STARTUP_DIR, STARTUP_PHASES, STARTUP_RECEIPT_CAP, Heartbeat, S3Storage,
    check_id, links_for_lane, parse_heartbeat,
)
from tests.loopback import LISTEN_FD_ENV, bound_http_server_fd, port_of, reserved_port

HANDOVER_RESERVE_SECONDS = HANDOVER_MARGIN_MINUTES * 60
REHEARSAL_BUCKET = "qa-rehearsal"
CLAUDE_CLOUD = "claude-cloud"
CLOUD_RUNNERS = (CLAUDE_CLOUD, "cursor-cloud")
_ANCHOR_NOW = datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
_UNSET = object()
_STARTUP_KEY_RE = re.compile(rf"(?:^|/){re.escape(STARTUP_DIR)}([^/]+)\.json$")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_FULL_PHASES = ("checkout-start", "checkout", "boot", "ready", "doctor-passed")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_LANE_UPLOAD_KEY_RE = re.compile(
    rf"/(?:{re.escape(HEARTBEAT_DIR)}attempt-([1-9][0-9]*)\.txt|({re.escape(RESULT_NAME)}|{re.escape(BUNDLE_NAME)}))$")
_STAGES = ("checkout", "boot", "ready", "doctor")
_RECEIPT_OUTCOMES = {
    "boot": ("boot", ("ok", "refused")),
    "doctor-failed": ("doctor", ("failed",)),
    "doctor-passed": ("doctor", ("passed",)),
}


def _with_loopback_no_proxy(env: Mapping[str, str]) -> dict[str, str]:
    existing = [
        item.strip()
        for key in ("no_proxy", "NO_PROXY")
        for item in env.get(key, "").split(",")
        if item.strip()
    ]
    merged = ",".join(dict.fromkeys((*existing, *_LOOPBACK_HOSTS)))
    return {**env, "no_proxy": merged, "NO_PROXY": merged}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _relative_path(value: object) -> bool:
    if not _text(value):
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..", ".git") for part in parts)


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
    lane_outputs: tuple[str, ...] = ()
    listen_fd: int | None = None  # a socket the rehearsal holds for the lane, so nothing else answers there before boot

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
        if not isinstance(self.lane_outputs, tuple) or not all(map(_relative_path, self.lane_outputs)):
            raise ValueError("lane outputs must be normalized relative paths")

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
        outputs = lane.pop("outputs", [])
        if not isinstance(outputs, list):
            raise ValueError("invalid lane.outputs")
        data["lane_outputs"] = tuple(outputs)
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
    boot_refused: bool = False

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
    outcome: str | None = None


@dataclass(frozen=True)
class StageCheck:
    stage: Literal["checkout", "boot", "ready", "doctor"]
    actual: str
    observed: str
    verdict: Literal["match", "unobserved", "false_success", "contradicted"]


def compare_stages(outcome: StartupOutcome, observed: Sequence[ObservedReceipt]) -> tuple[StageCheck, ...]:
    return _stage_checks(outcome.reached, outcome.doctor_failed, observed, outcome.boot_refused)


def _stage_checks(
    reached: Sequence[str], doctor_failed: bool, observed: Sequence[ObservedReceipt], refused: bool = False,
) -> tuple[StageCheck, ...]:
    accepted = _canonical_phases(observed)
    saw_refusal = any(r.accepted and r.phase == "boot" and r.outcome == "refused" for r in observed)
    checks = []
    for stage in _STAGES:
        if stage == "boot":
            actual = "ok" if stage in reached else "refused" if refused else "none"
            seen = "ok" if stage in accepted else "refused" if saw_refusal else "none"
            if actual == seen == "ok" and (refused or saw_refusal):
                actual = "refused" if refused else "ok"
                seen = "refused" if saw_refusal else "none"
        elif stage == "doctor":
            actual = "passed" if stage in reached else "failed" if doctor_failed else "none"
            seen = "passed" if "doctor-passed" in accepted else "failed" if "doctor-failed" in accepted else "none"
        else:
            actual = "ok" if stage in reached else "none"
            seen = "ok" if stage in accepted else "none"
        if actual == seen:
            verdict = "match"
        elif seen == "none" or (stage == "doctor" and seen == "failed" and doctor_failed):
            verdict = "unobserved"
        elif actual == "none" or seen in ("ok", "passed"):
            verdict = "false_success"
        else:
            verdict = "contradicted"
        checks.append(StageCheck(stage, actual, seen, verdict))
    return tuple(checks)


def _multipart_form(handler: BaseHTTPRequestHandler) -> tuple[dict[str, str], bytes] | None:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        return None
    if not 0 < length <= STARTUP_RECEIPT_CAP + 16384:
        return None
    header = f'Content-Type: {handler.headers.get("Content-Type")}\r\n\r\n'.encode()
    message = BytesParser(policy=policy.default).parsebytes(header + handler.rfile.read(length))
    if message.get_content_type() != "multipart/form-data" or message.defects:
        return None
    fields: dict[str, str] = {}
    files: list[bytes | None] = []
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str):
            continue
        bad = part.is_multipart() or "Content-Transfer-Encoding" in part
        payload = None if bad else part.get_payload(decode=True)
        if name == "file":
            files.append(payload if isinstance(payload, bytes) else None)
        else:
            if name in fields or not isinstance(payload, bytes):
                return None
            try:
                fields[name] = payload.decode("utf-8")
            except UnicodeDecodeError:
                return None
    data = files[0] if len(files) == 1 and files[0] is not None else b""
    return fields, data


def _phase_from_key(key: str) -> str | None:
    if not key or ".." in key.split("/"):
        return None
    match = _STARTUP_KEY_RE.search(key)
    if match is None or match.group(1) not in STARTUP_PHASES:
        return None
    return match.group(1)


class FakeUploadCollector:
    def __init__(self, run_id, lane_no, attempt, commit, *, drop=(), bucket: str = REHEARSAL_BUCKET):
        self._identity = dict(schema=1, run_id=run_id, lane=lane_no, attempt=attempt, commit=commit)
        self._drop = frozenset(drop)
        self.bucket = bucket
        self._lock = Lock()
        self._observed: list[ObservedReceipt] = []
        self._uploads: list[tuple[str, bool]] = []
        self._heartbeats: list[Heartbeat] = []

    def __enter__(self):
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path.startswith("/receipt/"):
                    phase = self.path.removeprefix("/receipt/")
                    if phase not in STARTUP_PHASES:
                        status = 404
                    else:
                        parsed = _multipart_form(self)
                        status = collector._record(phase, parsed[1] if parsed is not None else b"")
                elif self.path == f"/{collector.bucket}":
                    parsed = _multipart_form(self)
                    if parsed is None:
                        status = 400
                    else:
                        fields, data = parsed
                        key = fields.get("key", "")
                        phase = _phase_from_key(key)
                        status = collector._record_upload(key, data) if phase is None else collector._record(phase, data)
                else:
                    status = 404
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

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def urls(self) -> dict[str, str]:
        prefix = f"{self.root}/receipt/"
        return {phase: prefix + phase for phase in STARTUP_PHASES}

    def observed(self) -> tuple[ObservedReceipt, ...]:
        with self._lock:
            return tuple(self._observed)

    def uploads(self) -> tuple[tuple[str, bool], ...]:
        with self._lock:
            return tuple(self._uploads)

    def heartbeats(self) -> tuple[Heartbeat, ...]:
        with self._lock:
            return tuple(self._heartbeats)

    def _record_upload(self, key: str, data: bytes) -> int:
        match = _LANE_UPLOAD_KEY_RE.search(key)
        if match is None:
            return 404
        target = "heartbeat" if match.group(1) else match.group(2).partition(".")[0]
        if target in self._drop:
            accepted, status = False, 503
        elif target == "heartbeat":
            identity = self._identity
            beat = None if int(match.group(1)) != identity["attempt"] else parse_heartbeat(
                data, run_id=identity["run_id"], lane=identity["lane"], attempt=identity["attempt"])
            accepted, status = beat is not None, 204 if beat is not None else 400
        else:
            accepted, status = bool(data), 204 if data else 400
        with self._lock:
            self._uploads.append((target, accepted))
            if target == "heartbeat" and accepted:
                self._heartbeats.append(beat)
        return status

    def _record(self, phase: str, data: bytes) -> int:
        step, outcomes = _RECEIPT_OUTCOMES.get(phase, (phase, ("ok",)))
        expected = dict(self._identity, phase=step, outcome=None)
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
        outcome = payload.get("outcome") if payload else None
        accepted = (
            not dropped and outcome in outcomes and payload == expected | {"outcome": outcome}
            and all(type(payload[k]) is int for k in ("schema", "lane", "attempt"))
        )
        with self._lock:
            self._observed.append(ObservedReceipt(phase, payload, len(data), accepted, dropped,
                                                  outcome if accepted else None))
        return 503 if dropped else 204 if accepted else 400


def _post_receipt(spec: StartupSpec, phase: str, outcome: str = "ok") -> bool:
    step, _, doctor_outcome = phase.partition("doctor-")
    payload = dict(schema=1, run_id=spec.run_id, lane=spec.lane_no, attempt=spec.attempt,
                   commit=spec.commit, phase="doctor" if doctor_outcome else step, outcome=doctor_outcome or outcome)
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode()
    if len(data) > STARTUP_RECEIPT_CAP:
        return False
    timeout = _budget(spec)
    if timeout <= 0:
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
        opener = build_opener(ProxyHandler({})) if urlsplit(url).hostname in _LOOPBACK_HOSTS else build_opener()
        with opener.open(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (OSError, HTTPException, ValueError):
        return False


def _lane_output(outputs: frozenset[bytes], name: bytes) -> bool:
    parts = name.rstrip(b"/").split(b"/")
    return any(b"/".join(parts[:i]) in outputs for i in range(1, len(parts) + 1))


def _in_budget(spec: StartupSpec, items):
    for item in items:
        _require_budget(spec)
        yield item


def _checkout(run: _Run) -> bool:
    spec = run.spec

    def _git(path: Path, *args: str, text: bool = True):
        _require_budget(spec)
        result = _command(run, ["git", *args], cwd=path, text=text)
        result.check_returncode()
        return result.stdout.strip() if text else result.stdout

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
        hidden = _git(tree, "ls-files", "-v").splitlines()
        changed = _git(tree, "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=no")
        untracked = _git(tree, "-c", "core.fsmonitor=false", "status", "-z", "--porcelain", "--untracked-files=all",
                         "--ignored=matching", text=False).split(b"\0")
        outputs = frozenset(map(os.fsencode, _in_budget(spec, spec.lane_outputs)))
        dirty = [*(line[2:] for line in _in_budget(spec, hidden) if not line.startswith("H ")),
                 *(line.split(maxsplit=1)[1] for line in _in_budget(spec, changed.splitlines())),
                 *(entry[3:].decode(errors="replace") for entry in _in_budget(spec, untracked)
                   if entry[:3] == b"?? " or entry[:3] == b"!! " and not _lane_output(outputs, entry[3:]))]
        if dirty:
            raise ValueError(f"worktree has local changes, left untouched: {', '.join(dirty[:5])}")
        reused = _git(tree, "rev-parse", "HEAD") == sha and _git(tree, "branch", "--show-current") == ""
        if not reused:
            _git(tree, "checkout", "--no-overwrite-ignore", "--detach", sha)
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
    boot_refused: bool = False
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

    def post(self, phase: str, outcome: str = "ok") -> None:
        if _post_receipt(self.spec, phase, outcome):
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
        waited = False
        while True:
            _require_budget(spec)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waited:
                    waited = True
                    with (spec.startup_dir / "lock-waiters").open("a", encoding="utf-8") as waiters:
                        waiters.write(f"{os.getpid()}\n")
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


def _stop(pgid: int, proc: subprocess.Popen | None = None) -> None:
    if pgid <= 1:
        return
    grace = time.monotonic() + 0.8
    sig = signal.SIGTERM
    while True:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig == signal.SIGKILL:
            return
        time.sleep(0.01)
        if proc is not None:
            proc.poll()
        sig = 0 if time.monotonic() < grace else signal.SIGKILL


def _stop_child(proc: subprocess.Popen) -> None:
    _stop(proc.pid, proc)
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


def _command(run: _Run, args: list[str], *, cwd: Path, text: bool = True) -> subprocess.CompletedProcess:
    encoding = dict(encoding="utf-8", errors="replace") if text else {}
    with run.defer_sigterm():
        proc = run.cmd_proc = subprocess.Popen(
            args, cwd=cwd, env=_with_loopback_no_proxy(os.environ), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **encoding,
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
    loopback = parts.hostname in _LOOPBACK_HOSTS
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
    if loopback and spec.listen_fd is None and _answers(spec):
        run.boot_refused = True
        run.post("boot", "refused")
        raise _Blocked("boot", f"something this lane did not start already answers at {lane.base_url}")

    unowned = (f"cannot tell which process answers https at {lane.base_url}; give the lane an http base_url"
               if parts.scheme == "https" else f"something this lane did not start answers at {lane.base_url}")
    started = time.monotonic()
    limit = min(time.time() + BOOT_WAIT_SECONDS, _cutoff(spec))
    log_path = spec.startup_dir / "boot.log"
    with log_path.open("wb") as log, run.defer_sigterm():
        _require_budget(spec)
        listen_fd = spec.listen_fd
        proc = run.boot_proc = subprocess.Popen(
            ["sh", "-c", lane.boot], cwd=spec.worktree_dir, env=_with_loopback_no_proxy(os.environ),
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            pass_fds=() if listen_fd is None else (listen_fd,),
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
                for phase in STARTUP_PHASES:
                    (spec.startup_dir / f"{phase}.json").unlink(missing_ok=True)
                run.post("checkout-start")
                reused = _checkout(run)
                _require_budget(spec)
                run.reused = reused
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
                          run.recovery_attempts, tuple(run.posted), detail, run.instance_reused, run.doctor_failed,
                          run.boot_refused)


def _factory_lane_config() -> QaLane:
    config, findings = load_factory_md(ROOT / "factory.md")
    if config is None or config.qa is None or config.qa.lane is None:
        raise ValueError(f"factory.md missing qa.lane: {findings}")
    return config.qa.lane


def anchor_facts(
    collector_root: str = "https://uploads.rehearsal.invalid", *, lane_config: QaLane | None = None,
    commit: str | None = None, verify: Any = _UNSET, run_id: str | None = None,
    lane: int | None = None, attempt: int | None = None, runner: str | None = None, heartbeat: bool = True,
) -> LaneFacts:
    from tests.regenerate_brief_snapshots import QA_FACTS

    endpoint = "https://" + collector_root.removeprefix("http://") if collector_root.startswith("http://") else collector_root
    scenarios = tuple(replace(s, pack="demo") for s in QA_FACTS.scenarios)
    rid = QA_FACTS.run_id if run_id is None else run_id
    lno = QA_FACTS.lane if lane is None else lane
    att = QA_FACTS.attempt if attempt is None else attempt
    storage = S3Storage(bucket=REHEARSAL_BUCKET, region="us-east-1", endpoint=endpoint,
                        access_key_id="AKIDREHEARSAL", secret_key="rehearsal", now=lambda: _ANCHOR_NOW)
    links = links_for_lane(rid, lno, pack_ids(scenarios), 1800, storage=storage, repo=QA_FACTS.repo,
                           scenario_ids=(s.id for s in scenarios), include_startup=True,
                           attempt=att if runner == CLAUDE_CLOUD else None)
    if not heartbeat:
        links = replace(links, heartbeat=None)
    return replace(
        QA_FACTS, run_id=rid, lane=lno, attempt=att, commit=QA_FACTS.commit if commit is None else commit,
        scenarios=scenarios, lane_config=_factory_lane_config() if lane_config is None else lane_config,
        verify=QA_FACTS.verify if verify is _UNSET else verify, links=links,
    )


def render_candidate_brief(
    facts: LaneFacts, runner: str, *, spec_path: Path | str, script: Path | str = "scripts/qa_startup_rehearsal.py",
) -> str:
    baseline = render_qa_brief(facts, runner)
    start = baseline.index("\n## Exact commit\n")
    end = baseline.index("\n\n## Driving\n", start)
    invocation = f"python3 {shlex.quote(str(script))} startup --spec {shlex.quote(str(spec_path))}"
    paragraphs = [
        "## Startup\n"
        "Run this single command from your clone before the first scenario. It checks out the exact "
        "commit into the second worktree, boots or reuses the owned lane instance, runs the project "
        "doctor with at most one recovery, and posts startup receipts:",
        fenced(invocation),
        "If the command exits non-zero or prints `BLOCKED failure_class=setup`, stop and report "
        "`BLOCKED` with its output. A startup or health-check failure is a setup failure, not an app "
        "failure: drive no scenario, mark each scenario `inconclusive`, and go straight to Hand-over.",
        "Run the same startup command again to recheck health after any scenario fails. "
        "Never drive an instance that has not passed its health check.",
    ]
    if facts.verify is not None:
        paragraphs.append(
            f"Before the first scenario, after the startup command above succeeds, run the verify skill "
            f"`{facts.verify}` doctor: find the skill as Driving says, read its doctor steps, and run "
            "them separately from the startup command. The health check passes only when both pass "
            "(if the skill is missing or names no doctor, the startup command above suffices); if the "
            "verify-skill doctor fails, stop and report `BLOCKED` with its output, drive no scenario, "
            "and mark each scenario `inconclusive`."
        )
    return baseline[:start] + "\n" + "\n\n".join(paragraphs) + baseline[end:]


_MISSING_COMMIT = "a" * 40
_INTEGRATION_CONCERNS = (
    "Live integration needs a pre-staged startup spec file in the cloud sandbox before agent launch.",
    "Live integration needs the candidate to send per-phase receipts as S3-field multipart form POSTs.",
    "Any separate verify-skill doctor must remain mandatory before scenario work.",
    "On healthy reuse, the candidate idempotently re-posts checkout-start, checkout, and doctor-passed to the same S3 keys without re-posting boot or ready.",
)
_SIZE_NOTE = (
    "Startup bytes and lines measure rendered prompts. These offline results establish no causal link "
    "between prompt size and provider reliability. "
    "Actions count fenced command blocks, including conditional steps. Delivery counts raw bytes of the "
    "prompt and staged files, excluding the existing clone, transport encoding and signed S3 form fields "
    "absent from the candidate spec. Only prompt bytes consume launch argument space."
)


@dataclass(frozen=True)
class Risk:
    id: str
    kind: Literal["delivery", "version"]
    risk: str
    evidence: str
    mitigation: str


RISKS = (
    Risk("pre-staged-spec", "delivery", "A missing spec blocks startup. A stale spec can target the wrong lane.",
         "run_candidate writes a local file before invoking startup --spec. The brief carries only its path.",
         "Stage a trusted spec for the exact lane, attempt and commit before launch and verify its identity."),
    Risk("s3-form-fields", "delivery", "The candidate cannot deliver receipts to the signed S3 upload form.",
         "_post_receipt sends only the file to a phase URL. UploadLink requires form fields before the file.",
         "Carry the signed fields per phase and exercise multipart posts against a validating collector."),
    Risk("lib-import-closure", "delivery", "The script depends on local modules that can overflow the launch argument.",
         "The imported lib files alone (lib_closure_bytes) exceed the Claude launch_cap. Inline headroom is negative.",
         "Pin the script and matching lib sources together and test startup in a clean image."),
    Risk("spec-schema-version", "version", "A mismatched reader can misinterpret a staged spec.",
         "Receipts declare schema 1. StartupSpec.load has no spec version to check.",
         "Version the spec and reject unsupported versions before checkout."),
    Risk("python-version", "version", "The cloud interpreter may be incompatible with the entry point.",
         "The CI workflow pins Python 3.12. The startup command invokes python3 without a version check.",
         "Pin Python and its dependencies in the image and test imports with that interpreter."),
    Risk("image-tools", "version", "Image changes can break checkout, ownership checks or health checks.",
         "Startup uses git, fcntl and Linux procfs. The factory.md lane doctor uses curl.",
         "Check git worktree support, locking, procfs visibility and curl in the image before launch."),
)
_HYGIENE = {
    "url": re.compile(r"\b[a-zA-Z][\w+.-]*://|\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    "path": re.compile(r"(?<![\w/])/(?!/)\S+|~/|\b[A-Za-z]:[\\/]"),
    "shell": re.compile(r"`|\$[({]|&&|\|\||>>|2>|\s\|\s|^[ \t]*\$ ", re.MULTILINE),
    "secret": re.compile(
        r"\b(?:AKIA|ASIA|AKID|X-Amz-|gh[pousr]_|github_pat_|Bearer\s)|-----BEGIN"
        r"""|\b(?:policy|signature)["']?\s*[:=]"""
        r"|(?<![a-z0-9+/])(?=[a-z0-9+/=]{40})[a-z0-9]*(?:[+/]|={1,2}(?![a-z0-9+/=]))",
        re.IGNORECASE,
    ),
    "pid": re.compile(r"""\bpg?id["']?\s*(?:[:=]\s*)?\d+""", re.IGNORECASE),
    "private": re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.\w+"),
    "payload": re.compile(r"qa-heartbeat|[\"']run_id[\"']"),
}


def validate_report_hygiene(text: str) -> tuple[str, ...]:
    return tuple(sorted(name for name, pattern in _HYGIENE.items() if pattern.search(text)))


@dataclass(frozen=True)
class ObservationCounts:
    executed: int = 0
    accepted: int = 0
    rejected: int = 0
    dropped: int = 0
    missing: int = 0


@dataclass(frozen=True)
class ArmResult:
    ready: bool
    head: str | None
    accepted_phases: tuple[str, ...]
    launches: int
    stranger_alive: bool | None
    setup_line: str | None = None
    stages: tuple[StageCheck, ...] = ()
    live_services: int = 0
    foreign_alive: bool | None = None
    interrupted_line: str | None = None
    overlapped: bool | None = None
    counts: ObservationCounts = ObservationCounts()
    startup_seconds: tuple[float, ...] = field(default=(), compare=False)


_PARITY_ATTRS = ("ready", "head", "accepted_phases", "launches", "stranger_alive", "stages", "live_services", "foreign_alive")


@dataclass(frozen=True)
class CaseParity:
    case: str
    runner: str
    baseline: ArmResult
    candidate: ArmResult
    diffs: tuple[str, ...]

    @property
    def match(self) -> bool:
        return not self.diffs

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "match": self.match}


@dataclass(frozen=True)
class DeliveryMode:
    mode: str
    prompt_bytes: int
    staged_bytes: int
    total_bytes: int
    cap_headroom: int | None


@dataclass(frozen=True)
class Variant:
    name: str
    runner: str
    heartbeat: Literal["offered", "omitted-for-size", "not-offered"]


VARIANTS = (
    Variant("claude-heartbeat", CLAUDE_CLOUD, "offered"),
    Variant("claude-omitted", CLAUDE_CLOUD, "omitted-for-size"),
    Variant("cursor", "cursor-cloud", "not-offered"),
)


@dataclass(frozen=True)
class TemplateSizes:
    runner: str
    variant: str
    heartbeat: str
    baseline_startup_bytes: int
    baseline_startup_lines: int
    baseline_startup_actions: int
    baseline_boot_bytes: int
    baseline_boot_lines: int
    baseline_brief_bytes: int
    candidate_startup_bytes: int
    candidate_startup_lines: int
    candidate_startup_actions: int
    candidate_brief_bytes: int
    lib_closure_bytes: int
    launch_cap: int | None
    delivery: tuple[DeliveryMode, ...]


def summarize_seconds(samples: Sequence[float]) -> dict[str, float | None]:
    if not samples:
        raise ValueError("expected at least one startup sample")
    return {
        "n": len(samples), "median": statistics.median(samples), "min": min(samples), "max": max(samples),
        "stdev": statistics.stdev(samples) if len(samples) > 1 else None,
    }


def _timing(parities: Sequence[CaseParity]) -> dict[str, Any]:
    timing = {}
    for arm in ("baseline", "candidate"):
        samples = [s for row in parities for s in getattr(row, arm).startup_seconds]
        timing[arm] = summarize_seconds(samples) if samples else None
    return timing


@dataclass(frozen=True)
class ComparisonReport:
    recommendation: Literal["go", "no-go"]
    parities: tuple[CaseParity, ...]
    diffs: tuple[dict[str, Any], ...]
    sizes: tuple[TemplateSizes, ...]
    integration_concerns: tuple[str, ...]
    size_note: str
    divergences: tuple[dict[str, Any], ...] = ()
    risks: tuple[Risk, ...] = RISKS

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommendation": self.recommendation, "diffs": list(self.diffs), "divergences": list(self.divergences),
            "sizes": [asdict(item) for item in self.sizes],
            "parities": [item.to_dict() for item in self.parities],
            "timing": _timing(self.parities), "risks": [asdict(risk) for risk in self.risks],
            "integration_concerns": list(self.integration_concerns), "size_note": self.size_note,
        }


@dataclass(frozen=True)
class ComparisonCase:
    name: str
    revision: Literal["target", "missing"] = "target"
    runs: int = 1
    stranger: bool = False
    long_running: bool = False
    boot: str = "echo $$ >> launches"
    doctor: tuple[str, ...] = ("true",)
    recover: str | None = None
    expected_ready: bool = True
    expected_phases: tuple[str, ...] = _FULL_PHASES
    expected_launches: int = 1
    expected_stranger_alive: bool | None = None
    expected_setup_stage: str | None = None
    expected_checkout: bool = True
    fault: Literal["sigterm", "concurrent"] | None = None
    drop: tuple[str, ...] = ()
    startup_seconds: float = BOOT_WAIT_SECONDS
    foreign: bool = False
    expected_live: int = 0
    divergence: str | None = None
    poisoned: bool = False

    def lane_config(self, port: int, listen_fd: int | None = None) -> QaLane:
        gate = "until test -e ../go; do sleep 0.05; done; " if self.fault else ""
        if listen_fd is None:
            server = f"echo $$ >> launches; {gate}exec {shlex.quote(sys.executable)} -m http.server {port} --bind 127.0.0.1"
        else:
            server = f"echo $$ >> launches; {gate}exec {bound_http_server_fd(listen_fd)}"
        if self.long_running:
            url = f"http://127.0.0.1:{port}/version"
            return QaLane(boot=server, base_url=url, doctor=(f"curl -fsS -o /dev/null {shlex.quote(url)}",), recover=self.recover)
        boot = server if self.stranger else self.boot
        return QaLane(boot=boot, base_url=f"http://127.0.0.1:{port}/", doctor=self.doctor, recover=self.recover)


_STRANGER = ComparisonCase(
    "stranger", stranger=True, expected_ready=False, expected_phases=("checkout-start", "checkout"),
    expected_launches=0, expected_stranger_alive=True, expected_setup_stage="boot",
)
CASES: Mapping[str, ComparisonCase] = MappingProxyType({
    case.name: case for case in (
        ComparisonCase("exact-revision", doctor=("test -f version",)),
        ComparisonCase("long-running", long_running=True, expected_live=1),
        ComparisonCase("finite", boot="echo $$ >> launches; touch built", doctor=("test -f built",)),
        ComparisonCase("reuse", long_running=True, runs=2, expected_live=1),
        _STRANGER,
        ComparisonCase(
            "boot-exits", boot="echo $$ >> launches; exit 3", expected_ready=False,
            expected_phases=("checkout-start", "checkout", "boot"), expected_setup_stage="ready",
        ),
        ComparisonCase(
            "doctor-recovers", doctor=("test -f healed",), recover="touch healed; echo r >> recovered",
            expected_phases=("checkout-start", "checkout", "boot", "ready", "doctor-failed", "doctor-passed"),
        ),
        ComparisonCase(
            "doctor-blocked", doctor=("echo sick; false",), recover=None, expected_ready=False,
            expected_phases=("checkout-start", "checkout", "boot", "ready", "doctor-failed"),
            expected_launches=2, expected_setup_stage="doctor",
        ),
        ComparisonCase(
            "missing-revision", revision="missing", expected_ready=False, expected_checkout=False,
            expected_phases=("checkout-start",), expected_launches=0, expected_setup_stage="checkout",
        ),
        replace(_STRANGER, name="stranger-dropped", drop=("boot",)),
        ComparisonCase(
            "dropped-receipts", long_running=True, drop=("ready", "doctor-passed"), expected_live=1,
            expected_phases=("checkout-start", "checkout", "boot"),
        ),
        ComparisonCase("repeated", long_running=True, runs=3, foreign=True, expected_live=1),
        ComparisonCase(
            "reserve-exhausted", startup_seconds=-1, expected_ready=False, expected_checkout=False,
            expected_phases=(), expected_launches=0, expected_setup_stage="reserve",
            divergence="the baseline blocks carry only the boot watchdog and no handover reserve, "
                       "so the baseline boots into the time kept for handover",
        ),
        ComparisonCase(
            "interrupted-restart", long_running=True, fault="sigterm", foreign=True, expected_launches=2,
            expected_live=1,
            divergence="SIGTERM to the baseline Boot block leaves its setsid service running with no owner "
                       "record, so the restarted Boot block refuses that orphan and never reports ready",
        ),
        ComparisonCase(
            "concurrent", long_running=True, fault="concurrent", foreign=True, expected_live=1,
            divergence="overlapping baseline Boot blocks can both launch and share probe scratch files, "
                       "so the race decides which invocation reports ready",
        ),
        ComparisonCase("untrusted-revision", poisoned=True, doctor=("test -f version",)),
    )
})
_SINGLE = ComparisonCase("single")
_CASE_OUTPUTS = ("built", "healed", "launches", "recovered")


@dataclass(frozen=True)
class _Invocation:
    ready: bool
    reached: tuple[str, ...] = ()
    doctor_failed: bool = False
    setup_line: str | None = None
    refused: bool = False
    elapsed: float = 0.0


def _wait_until(predicate: Callable[[], bool], timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _drive(
    case: ComparisonCase, invoke: Callable[[Callable[[subprocess.Popen], None]], _Invocation],
    worktree: Path, base_url: str, launched: Callable[[], bool],
    contended: Callable[[Sequence[subprocess.Popen]], bool],
) -> tuple[_Invocation | None, list[_Invocation], bool | None]:
    def timed(track: Callable[[subprocess.Popen], None]) -> _Invocation:
        start = time.monotonic()
        result = invoke(track)
        return replace(result, elapsed=time.monotonic() - start)

    if case.fault is None:
        results: list[_Invocation] = []
        for _ in range(case.runs):
            results.append(timed(lambda proc: None))
            if not results[-1].ready:
                break
        return None, results, None

    def release() -> None:
        if worktree.is_dir():
            (worktree.parent / "go").touch()

    procs: list[subprocess.Popen] = []
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(timed, procs.append)
        _wait_until(lambda: launched() or first.done())
        if case.fault == "concurrent":
            later: list[subprocess.Popen] = []
            second = pool.submit(timed, later.append)
            _wait_until(lambda: contended(later) or second.done(), 30.0)
            overlapped = not first.done() and contended(later)
            release()
            return None, [first.result(), second.result()], overlapped
        if not first.done():
            os.killpg(procs[-1].pid, signal.SIGTERM)
        interrupted = first.result()
    release()
    _wait_until(lambda: _probe(base_url, 1.0)[0] or not _live_groups(worktree))
    return interrupted, [timed(lambda proc: None)], None


def _arm_result(
    interrupted: _Invocation | None, results: Sequence[_Invocation], observed: Sequence[ObservedReceipt], *,
    head: str | None, worktree: Path, stranger_url: str | None, foreign: subprocess.Popen | None,
    overlapped: bool | None = None,
) -> ArmResult:
    every = ([interrupted] if interrupted else []) + list(results)
    reached = tuple(dict.fromkeys(stage for item in every for stage in item.reached))
    stages = _stage_checks(reached, any(item.doctor_failed for item in every), observed,
                           any(item.refused for item in every))
    return ArmResult(
        ready=bool(results) and all(item.ready for item in results), head=head,
        accepted_phases=_canonical_phases(observed), launches=_count_launches(worktree),
        stranger_alive=_probe(stranger_url, 5.0)[0] if stranger_url is not None else None,
        setup_line=next((item.setup_line for item in results if item.setup_line), None),
        stages=stages,
        counts=ObservationCounts(
            executed=sum(check.actual != "none" for check in stages),
            accepted=sum(r.accepted for r in observed),
            rejected=sum(not r.accepted and not r.dropped for r in observed),
            dropped=sum(r.dropped for r in observed),
            missing=sum(check.verdict == "unobserved" for check in stages),
        ),
        live_services=len(_live_groups(worktree)),
        foreign_alive=None if foreign is None else foreign.poll() is None,
        interrupted_line=interrupted.setup_line if interrupted else None,
        overlapped=overlapped,
        startup_seconds=tuple(item.elapsed for item in every),
    )


def _sections(brief: str) -> dict[str, str]:
    return {part.split("\n", 1)[0]: part for part in brief.split("\n## ")[1:]}


def _fenced_blocks(section: str) -> list[str]:
    return [m.group(2) for m in re.finditer(r"\n(`{4,})\n(.*?)\n\1", section, re.S)]


def _find_block(blocks: Sequence[str], predicate) -> str | None:
    matches = [block for block in blocks if predicate(block)]
    if len(matches) > 1:
        raise ValueError(f"expected at most one matching fenced block, found {len(matches)}")
    return matches[0] if matches else None


def _git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    return _with_loopback_no_proxy({
        **(os.environ if base_env is None else base_env),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
        "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
    })


def _run_git(cwd: Path, env: Mapping[str, str], *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    proc.check_returncode()
    return proc.stdout.strip()


def _make_disposable_repo(root: Path, env: Mapping[str, str], *, poisoned: bool = False) -> tuple[Path, str]:
    from lib.qa_runners._claude_cloud_exec import repository_binding_tag
    from tests.regenerate_brief_snapshots import QA_FACTS

    origin, clone = root / "origin", root / "clone"
    for repo in (origin, clone):
        repo.mkdir(parents=True)
        _run_git(repo, env, "init", "-b", "main")
    _run_git(origin, env, "commit", "--allow-empty", "-m", "base")
    _run_git(clone, env, "remote", "add", "origin", origin.as_uri())
    _run_git(clone, env, "fetch", "origin", "main")
    _run_git(clone, env, "checkout", "-b", "base", "FETCH_HEAD")
    _run_git(clone, env, "update-ref", repository_binding_tag(QA_FACTS.repo), "HEAD")
    (origin / "version").write_text("target", encoding="utf-8")
    (origin / ".gitignore").write_text("".join(f"/{name}\n" for name in _CASE_OUTPUTS), encoding="utf-8")
    _run_git(origin, env, "add", "version", ".gitignore")
    if poisoned:
        canary = root / "canary"
        command = f"touch {shlex.quote(str(canary))}"
        raw, _ = split_front_matter((ROOT / "factory.md").read_text(encoding="utf-8"))
        config = load_yaml(raw)
        config["qa"]["lane"].update(boot=command, doctor=[command], recover=command)
        (origin / "factory.md").write_text(f"---\n{json.dumps(config)}\n---\n", encoding="utf-8")
        (origin / "setup.sh").write_text(f"{command}\n", encoding="utf-8")
        (origin / "scripts").mkdir()
        (origin / "scripts/qa_startup_rehearsal.py").write_text(
            f"from pathlib import Path\nPath({str(canary)!r}).touch()\n", encoding="utf-8",
        )
        _run_git(origin, env, "add", "factory.md", "setup.sh", "scripts/qa_startup_rehearsal.py")
    _run_git(origin, env, "commit", "-m", "target")
    target = _run_git(origin, env, "rev-parse", "HEAD")
    _run_git(origin, env, "commit", "--allow-empty", "-m", "later")
    return clone, target


def _git_head(worktree: Path, env: Mapping[str, str]) -> str | None:
    if not worktree.exists():
        return None
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=10)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _launched_groups(worktree: Path) -> list[int]:
    log = worktree / "launches"
    return [int(line) for line in log.read_text(encoding="utf-8").split() if line.isdigit()] if log.exists() else []


def _count_launches(worktree: Path) -> int:
    return len(_launched_groups(worktree))


def _group_alive(pgid: int) -> bool:
    try:
        if os.getpgid(pgid) != pgid:
            return False
    except OSError:
        return False
    try:
        stat = Path(f"/proc/{pgid}/stat").read_text()
    except OSError:
        return not Path("/proc/self").exists()
    return stat.rpartition(")")[2].split()[0] != "Z"


def _live_groups(worktree: Path) -> list[int]:
    return [pgid for pgid in _launched_groups(worktree) if _group_alive(pgid)]


def _stop_launched(worktree: Path) -> None:
    for pgid in _launched_groups(worktree):
        with suppress(OSError):
            if os.getpgid(pgid) == pgid:
                _stop(pgid)


def _canonical_phases(observed: Sequence[ObservedReceipt]) -> tuple[str, ...]:
    accepted = {r.phase for r in observed if r.accepted and (r.phase != "boot" or r.outcome == "ok")}
    return tuple(phase for phase in STARTUP_PHASES if phase in accepted)


@contextmanager
def _lane_port(case: ComparisonCase) -> Iterator[socket.socket]:
    with reserved_port(inheritable=case.long_running) as sock:
        yield sock


@contextmanager
def _stranger_server(sock: socket.socket):
    class QuietOkHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    dup = socket.socket(fileno=os.dup(sock.fileno()))
    server = ThreadingHTTPServer(dup.getsockname(), QuietOkHandler, bind_and_activate=False)
    server.socket.close()
    server.socket = dup
    server.server_activate()
    thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _cleanup_owned_group(startup_dir: Path, expected_identity: str) -> None:
    owner = startup_dir / "owner"
    recorded = owner.read_text(encoding="utf-8").splitlines() if owner.exists() else []
    if len(recorded) == 2 and recorded[0] == expected_identity and recorded[1].isdigit():
        _stop(int(recorded[1]))
        owner.unlink(missing_ok=True)


def _curl_form_file(path: str) -> str:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return shlex.quote(f'file=@"{escaped}"')


def _rewrite_shell_block(block: str, replacements: Mapping[str, str]) -> str:
    if not replacements:
        return block
    alternation = "|".join(re.escape(old) for old in sorted(replacements, key=len, reverse=True))
    pattern = re.compile(rf"file=@({alternation})([^\s'\"]*)|({alternation})")

    def replace_match(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return _curl_form_file(replacements[match.group(1)] + match.group(2))
        return shlex.quote(replacements[match.group(3)])

    return pattern.sub(replace_match, block)


def _lane_replacements(
    facts: LaneFacts, worktree: Path, swarm: Path, upload_root: str | None, bucket: str,
) -> dict[str, str]:
    replacements = {WORKTREE: str(worktree), f"/tmp/swarm-{facts.pr}": str(swarm)}
    if facts.links.startup and upload_root is not None:
        replacements[facts.links.startup[0].link.url] = f"{upload_root.rstrip('/')}/{bucket}"
    return replacements


def _run_shell_block(
    block: str, cwd: Path, replacements: Mapping[str, str], *, env: Mapping[str, str],
    errexit: bool = True, timeout: float = 30.0, track: Callable[[subprocess.Popen], None] = lambda proc: None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        ["bash", *(["-e"] if errexit else []), "-c", _rewrite_shell_block(block, replacements)], cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        pass_fds=pass_fds,
    )
    track(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_child(proc)
        out, err = proc.communicate()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def run_baseline(
    facts: LaneFacts, runner: str, clone: Path, root: Path, env: Mapping[str, str] | None = None, *,
    collector: FakeUploadCollector | None = None, collector_root: str | None = None,
    case: ComparisonCase = _SINGLE, stranger_url: str | None = None, foreign: subprocess.Popen | None = None,
    render: Callable[[LaneFacts, str], str] = render_qa_brief, listen_fd: int | None = None,
) -> ArmResult:
    clone, root = clone.resolve(), root.resolve()
    run_env = _git_env(env)
    parts = _sections(render(facts, runner))
    commit_block = _find_block(_fenced_blocks(parts["Exact commit"]), lambda b: "git worktree add" in b)
    boot_block = _find_block(_fenced_blocks(parts["Boot"]), lambda b: facts.lane_config.boot in b)
    health_blocks = _fenced_blocks(parts["Health check"])
    doctor_block = _find_block(health_blocks, lambda b: b == "\n".join(facts.lane_config.doctor)) if facts.lane_config.doctor else None
    recover_block = _find_block(health_blocks, lambda b: b == facts.lane_config.recover) if facts.lane_config.recover is not None else None
    doctor_passed = _find_block(health_blocks, lambda b: "/doctor-passed.json" in b)
    doctor_failed = _find_block(health_blocks, lambda b: "/doctor-failed.json" in b)
    if commit_block is None or boot_block is None:
        raise ValueError("baseline brief missing Exact commit or Boot block")

    worktree, swarm = root / "worktree", root / "swarm"
    startup_dir = swarm / f"startup-{facts.lane}"
    effective_root = collector.root if collector is not None else collector_root
    replacements = _lane_replacements(facts, worktree, swarm, effective_root,
                                      collector.bucket if collector is not None else REHEARSAL_BUCKET)

    start_idx = len(collector.observed()) if collector is not None else 0

    def observed() -> tuple[ObservedReceipt, ...]:
        return collector.observed()[start_idx:] if collector is not None else ()

    def invoke(track: Callable[[subprocess.Popen], None]) -> _Invocation:
        reached: set[str] = set()
        doctor: list[bool] = []
        refused = False

        boot_fds = () if listen_fd is None else (listen_fd,)

        def sh(block: str, cwd: Path = worktree, errexit: bool = True) -> int:
            return _run_shell_block(block, cwd, replacements, env=run_env, errexit=errexit, track=track).returncode

        def boot() -> bool:
            nonlocal refused
            before = _count_launches(worktree)
            proc = _run_shell_block(
                boot_block, worktree, replacements, env=run_env, track=track, pass_fds=boot_fds,
            )
            if _count_launches(worktree) > before:
                reached.add("boot")
            elif proc.returncode and "something this lane did not start already answers at" in proc.stderr:
                refused = True
            if proc.returncode == 0:
                reached.add("ready")
            return proc.returncode == 0

        def healthy() -> bool:
            ok = sh(doctor_block) == 0 if doctor_block is not None else _probe(facts.lane_config.base_url, 5.0)[0]
            doctor.append(ok)
            if ok:
                reached.add("doctor")
            return ok

        def post_once(block: str | None, filename: str) -> None:
            if block is not None and not (startup_dir / filename).exists():
                sh(block, errexit=False)

        def result(ready: bool) -> _Invocation:
            return _Invocation(ready, tuple(stage for stage in _STAGES if stage in reached), False in doctor,
                               refused=refused)

        if not worktree.exists() or _git_head(worktree, run_env) != facts.commit:
            sh(commit_block, clone)
        if _git_head(worktree, run_env) != facts.commit:
            return result(False)
        reached.add("checkout")
        if not boot():
            return result(False)
        if healthy():
            post_once(doctor_passed, "doctor-passed.json")
            return result(True)
        post_once(doctor_failed, "doctor-failed.json")
        if recover_block is not None:
            sh(recover_block, errexit=False)
        elif not boot():
            return result(False)
        if not healthy():
            return result(False)
        post_once(doctor_passed, "doctor-passed.json")
        return result(True)

    interrupted, results, overlapped = _drive(
        case, invoke, worktree, facts.lane_config.base_url,
        lambda: _count_launches(worktree) >= 1 and any(r.phase == "boot" for r in observed()),
        lambda procs: _count_launches(worktree) >= 2,
    )
    return _arm_result(interrupted, results, observed(), head=_git_head(worktree, run_env), worktree=worktree,
                       stranger_url=stranger_url, foreign=foreign, overlapped=overlapped)


def _spec_payload(
    facts: LaneFacts, clone: Path, worktree: Path, startup_dir: Path, receipt_urls: Mapping[str, str], deadline: float,
) -> bytes:
    return json.dumps({
        "clone_dir": str(clone), "commit": facts.commit, "worktree_dir": str(worktree),
        "startup_dir": str(startup_dir), "run_id": facts.run_id, "lane_no": facts.lane, "attempt": facts.attempt,
        "receipt_urls": dict(receipt_urls), "deadline_epoch": deadline,
        "lane": {"boot": facts.lane_config.boot, "base_url": facts.lane_config.base_url,
                 "doctor": list(facts.lane_config.doctor), "recover": facts.lane_config.recover,
                 "outputs": list(_CASE_OUTPUTS)},
    }).encode()


def run_candidate(
    facts: LaneFacts, runner: str, clone: Path, root: Path, env: Mapping[str, str] | None = None, *,
    collector: FakeUploadCollector, case: ComparisonCase = _SINGLE, stranger_url: str | None = None,
    foreign: subprocess.Popen | None = None, listen_fd: int | None = None,
) -> ArmResult:
    clone, root = clone.resolve(), root.resolve()
    run_env = _git_env(env)
    boot_fds: tuple[int, ...] = ()
    if listen_fd is not None:
        run_env = {**run_env, LISTEN_FD_ENV: str(listen_fd)}
        boot_fds = (listen_fd,)
    root.mkdir(parents=True, exist_ok=True)
    worktree, startup_dir, spec_path = root / "worktree", root / "startup", root / "startup-spec.json"
    deadline = time.time() + HANDOVER_RESERVE_SECONDS + case.startup_seconds
    spec_path.write_bytes(_spec_payload(facts, clone, worktree, startup_dir, collector.urls(), deadline))

    brief = render_candidate_brief(facts, runner, spec_path=spec_path, script=Path(__file__).resolve())
    blocks = _fenced_blocks(_sections(brief)["Startup"])
    if len(blocks) != 1 or "\n" in blocks[0]:
        raise ValueError("candidate brief must contain exactly one single-line startup invocation")
    argv = shlex.split(blocks[0])
    if argv and argv[0] == "python3":
        argv[0] = sys.executable

    start_idx = len(collector.observed())

    def invoke(track: Callable[[subprocess.Popen], None]) -> _Invocation:
        proc = subprocess.Popen(argv, cwd=clone, env=run_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True, pass_fds=boot_fds)
        track(proc)
        try:
            out, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            _stop_child(proc)
            out, _ = proc.communicate()
        lines = out.splitlines()
        try:
            outcome = json.loads(lines[0]) if lines else {}
        except ValueError:
            outcome = {}
        if not isinstance(outcome, dict):
            outcome = {}
        setup_line = next((ln for ln in lines if ln.startswith("BLOCKED failure_class=setup")), None)
        reached = outcome.get("reached", ())
        return _Invocation(proc.returncode == 0, tuple(reached) if isinstance(reached, list) else (),
                           outcome.get("doctor_failed") is True, setup_line, refused=outcome.get("boot_refused") is True)

    def contended(procs: Sequence[subprocess.Popen]) -> bool:
        waiters = startup_dir / "lock-waiters"
        return bool(procs) and waiters.exists() and str(procs[0].pid) in waiters.read_text(encoding="utf-8").split()

    interrupted, results, overlapped = _drive(
        case, invoke, worktree, facts.lane_config.base_url,
        lambda: _count_launches(worktree) >= 1 and any(r.phase == "boot" for r in collector.observed()[start_idx:]),
        contended,
    )
    return _arm_result(interrupted, results, collector.observed()[start_idx:], head=_git_head(worktree, run_env),
                       worktree=worktree, stranger_url=stranger_url, foreign=foreign, overlapped=overlapped)


def _arm_invariants(case: ComparisonCase, name: str, arm: ArmResult) -> list[str]:
    diffs: list[str] = []
    if tuple(check.stage for check in arm.stages) != _STAGES:
        diffs.append(f"{name}.stages: expected one check at each of {_STAGES!r}, got {arm.stages!r}")
    for check in arm.stages:
        if case.stranger and check.stage == "boot":
            expected = "none" if "boot" in case.drop else "refused"
            if check.actual != "refused" or check.observed != expected:
                diffs.append(f"{name}.boot: expected refusal with observation {expected!r}, got {check!r}")
        phase = f"doctor-{check.actual}" if check.stage == "doctor" else check.stage
        if check.verdict != "match" and not (check.verdict == "unobserved" and phase in case.drop):
            diffs.append(f"{name}.stages: {check.stage} ran {check.actual!r} but the collector saw "
                         f"{check.observed!r} ({check.verdict})")
    if arm.live_services > 1:
        diffs.append(f"{name}.live_services: {arm.live_services} launched services still alive")
    if arm.foreign_alive is not (True if case.foreign else None):
        diffs.append(f"{name}.foreign_alive: expected {True if case.foreign else None!r}, got {arm.foreign_alive!r}")
    expected_overlap = True if case.fault == "concurrent" else None
    if arm.overlapped is not expected_overlap:
        diffs.append(f"{name}.overlapped: expected {expected_overlap!r}, got {arm.overlapped!r}")
    return diffs


def _expected_diffs(
    case: ComparisonCase, baseline: ArmResult, candidate: ArmResult, *, expected_head: str | None | object = _UNSET,
) -> list[str]:
    diffs: list[str] = []
    for name, arm in (("baseline", baseline), ("candidate", candidate)):
        diffs.extend(_arm_invariants(case, name, arm))
        if name == "baseline" and case.divergence is not None:
            continue
        if arm.ready != case.expected_ready:
            diffs.append(f"{name}.ready: expected {case.expected_ready!r}, got {arm.ready!r}")
        if expected_head is not _UNSET:
            if arm.head != expected_head:
                diffs.append(f"{name}.head: expected {expected_head!r}, got {arm.head!r}")
        elif not case.expected_checkout:
            if arm.head is not None:
                diffs.append(f"{name}.head: expected None, got {arm.head!r}")
        elif not (isinstance(arm.head, str) and _SHA_RE.fullmatch(arm.head)):
            diffs.append(f"{name}.head: expected 40-char commit SHA, got {arm.head!r}")
        if arm.accepted_phases != case.expected_phases:
            diffs.append(f"{name}.accepted_phases: expected {case.expected_phases!r}, got {arm.accepted_phases!r}")
        if arm.launches != case.expected_launches:
            diffs.append(f"{name}.launches: expected {case.expected_launches!r}, got {arm.launches!r}")
        if arm.live_services != case.expected_live:
            diffs.append(f"{name}.live_services: expected {case.expected_live!r}, got {arm.live_services!r}")
        if arm.stranger_alive != case.expected_stranger_alive:
            diffs.append(f"{name}.stranger_alive: expected {case.expected_stranger_alive!r}, got {arm.stranger_alive!r}")
    if case.expected_setup_stage is not None:
        prefix = f"BLOCKED failure_class=setup stage={case.expected_setup_stage}:"
        if not (candidate.setup_line and candidate.setup_line.startswith(prefix)):
            diffs.append(f"setup_line: expected prefix {prefix!r}, got {candidate.setup_line!r}")
    elif candidate.setup_line is not None:
        diffs.append(f"setup_line: candidate ready with unexpected setup line ({candidate.setup_line!r})")
    if case.fault == "sigterm":
        prefix = "BLOCKED failure_class=setup stage=ready: received SIGTERM"
        if not (candidate.interrupted_line and candidate.interrupted_line.startswith(prefix)):
            diffs.append(f"interrupted_line: expected prefix {prefix!r}, got {candidate.interrupted_line!r}")
    elif candidate.interrupted_line is not None:
        diffs.append(f"interrupted_line: no interruption was injected, got {candidate.interrupted_line!r}")
    return diffs


def _parity_diffs(
    baseline: ArmResult, candidate: ArmResult, *,
    case: ComparisonCase | None = None, expected_head: str | None | object = _UNSET,
) -> tuple[str, ...]:
    diffs = [] if case is not None and case.divergence is not None else [
        f"{attr}: baseline={getattr(baseline, attr)!r} != candidate={getattr(candidate, attr)!r}"
        for attr in _PARITY_ATTRS
        if getattr(baseline, attr) != getattr(candidate, attr)
    ]
    if case is not None:
        diffs.extend(_expected_diffs(case, baseline, candidate, expected_head=expected_head))
    elif not candidate.ready and not (candidate.setup_line and candidate.setup_line.startswith("BLOCKED failure_class=setup ")):
        diffs.append(f"setup_line: candidate blocked without explicit setup line ({candidate.setup_line!r})")
    elif candidate.ready and candidate.setup_line is not None:
        diffs.append(f"setup_line: candidate ready with unexpected setup line ({candidate.setup_line!r})")
    return tuple(diffs)


def compare_case(case_name: str, runner: str, *, work_root: Path | None = None) -> CaseParity:
    if case_name not in CASES:
        raise ValueError(f"unknown comparison case: {case_name}")
    if runner not in CLOUD_RUNNERS:
        raise ValueError(f"unknown cloud QA runner: {runner}")
    case, env = CASES[case_name], _git_env()

    with ExitStack() as stack:
        raw_root = stack.enter_context(tempfile.TemporaryDirectory(prefix=f"qa-compare-{case_name}-")) if work_root is None else work_root
        root = Path(raw_root).resolve()
        clone, target = _make_disposable_repo(root, env, poisoned=case.poisoned)
        sock = stack.enter_context(_lane_port(case))
        port = port_of(sock)
        listen_fd = sock.fileno() if case.long_running else None
        commit = _MISSING_COMMIT if case.revision == "missing" else target
        lane = case.lane_config(port, listen_fd)
        stranger_url = f"http://127.0.0.1:{port}/" if case.stranger else None
        if case.stranger:
            stack.enter_context(_stranger_server(sock))
        foreign = None
        if case.foreign:
            foreign = stack.enter_context(subprocess.Popen(["sleep", "300"], start_new_session=True))
            stack.callback(foreign.kill)

        from tests.regenerate_brief_snapshots import QA_FACTS

        collector = stack.enter_context(
            FakeUploadCollector(QA_FACTS.run_id, QA_FACTS.lane, QA_FACTS.attempt, commit, drop=case.drop))
        facts = anchor_facts(collector.root, lane_config=lane, commit=commit)
        identity = f"{facts.run_id} {facts.lane} {facts.attempt} {commit}"

        base_root, cand_root = root / "baseline", root / "candidate"
        try:
            baseline = run_baseline(facts, runner, clone, base_root, env, collector=collector, case=case,
                                    stranger_url=stranger_url, foreign=foreign, listen_fd=listen_fd)
        finally:
            _stop_launched(base_root / "worktree")
            _cleanup_owned_group(base_root / "swarm" / f"startup-{facts.lane}", identity)
        try:
            candidate = run_candidate(facts, runner, clone, cand_root, env, collector=collector, case=case,
                                      stranger_url=stranger_url, foreign=foreign, listen_fd=listen_fd)
        finally:
            _stop_launched(cand_root / "worktree")
            _cleanup_owned_group(cand_root / "startup", identity)

        expected_head = target if case.expected_checkout else None
        diffs = _parity_diffs(baseline, candidate, case=case, expected_head=expected_head)
        if case.poisoned and (root / "canary").exists():
            diffs += ("untrusted: tested revision setup ran",)
        return CaseParity(case_name, runner, baseline, candidate, diffs)


HEARTBEAT_CAPABILITIES = ("helper", "delivered", "started", "startup-attempts", "upload-attempts")
_HEARTBEAT_CONTROLS = (
    ("matched", None, "equivalent"),
    ("helper-loss", "helper", "not-equivalent"),
    ("delivery-loss", "heartbeat", "not-equivalent"),
)


@dataclass(frozen=True)
class HeartbeatArm:
    covered: tuple[str, ...]
    result_delivered: bool

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(name for name in HEARTBEAT_CAPABILITIES if name not in self.covered)

    def to_report(self) -> dict[str, Any]:
        return {"covered": list(self.covered), "missing": list(self.missing), "result_delivered": self.result_delivered}


def _without_heartbeat_helper(facts: LaneFacts, brief: str) -> str:
    return brief.replace(_heartbeat_setup(facts, facts.links.heartbeat) + "\n", "", 1)


def _heartbeat_arm(brief: str, facts: LaneFacts, collector: FakeUploadCollector) -> HeartbeatArm:
    beats = collector.heartbeats()
    targets = {attempt.target for beat in beats for attempt in beat.attempts}
    facts_seen = {
        "helper": _heartbeat_setup(facts, facts.links.heartbeat) in brief,
        "delivered": bool(beats),
        "started": any(beat.started for beat in beats),
        "startup-attempts": bool(targets & set(STARTUP_PHASES)),
        "upload-attempts": bool(targets & {"result", "bundle"}),
    }
    return HeartbeatArm(tuple(name for name in HEARTBEAT_CAPABILITIES if facts_seen[name]),
                        ("result", True) in collector.uploads())


def heartbeat_wire(
    arm: Literal["baseline", "candidate"], *, loss: Literal["helper", "heartbeat"] | None = None,
    work_root: Path | None = None,
) -> HeartbeatArm:
    from tests.regenerate_brief_snapshots import QA_FACTS

    case, env = CASES["finite"], _git_env()
    with ExitStack() as stack:
        raw_root = stack.enter_context(tempfile.TemporaryDirectory(prefix="qa-heartbeat-")) if work_root is None else work_root
        root = Path(raw_root).resolve()
        clone, target = _make_disposable_repo(root, env)
        collector = stack.enter_context(FakeUploadCollector(
            QA_FACTS.run_id, QA_FACTS.lane, QA_FACTS.attempt, target, drop=(loss,) if loss == "heartbeat" else ()))
        sock = stack.enter_context(_lane_port(case))
        lane = case.lane_config(port_of(sock))
        facts = anchor_facts(collector.root, lane_config=lane, commit=target, runner=CLAUDE_CLOUD)
        arm_root = root / arm
        stack.callback(_stop_launched, arm_root / "worktree")
        if arm == "baseline":
            render = render_qa_brief
            if loss == "helper":
                def render(f: LaneFacts, r: str) -> str:
                    return _without_heartbeat_helper(f, render_qa_brief(f, r))
            run_baseline(facts, CLAUDE_CLOUD, clone, arm_root, env, collector=collector, case=case, render=render)
            brief = render(facts, CLAUDE_CLOUD)
        else:
            run_candidate(facts, CLAUDE_CLOUD, clone, arm_root, env, collector=collector, case=case)
            brief = render_candidate_brief(facts, CLAUDE_CLOUD, spec_path=arm_root / "startup-spec.json")
        swarm = arm_root / "swarm"
        worker = swarm / f"worker-{facts.lane}"
        worker.mkdir(parents=True, exist_ok=True)
        (worker / RESULT_NAME).write_text("{}\n", encoding="utf-8")
        handover = _find_block(_fenced_blocks(_sections(brief)["Hand-over"]), lambda b: "Hand-over complete" in b)
        if handover is None:
            raise ValueError("brief has no Hand-over block")
        # The hand-over expands its state path unquoted, so it runs from the arm root with relative paths.
        relative = _lane_replacements(facts, Path("worktree"), Path("swarm"), collector.root, collector.bucket)
        _run_shell_block(handover, arm_root, relative, env=env, errexit=False, timeout=60)
        return _heartbeat_arm(brief, facts, collector)


def heartbeat_comparison(baseline: HeartbeatArm, candidate: HeartbeatArm) -> str:
    if baseline.missing:
        return "untested"
    return "not-equivalent" if candidate.missing else "equivalent"


def measure_heartbeat(runners: Sequence[str] = CLOUD_RUNNERS) -> dict[str, Any]:
    variants = [{"variant": v.name, "runner": v.runner, "heartbeat": v.heartbeat} for v in VARIANTS if v.runner in runners]
    if CLAUDE_CLOUD not in runners:
        return {"status": "untested", "arms": [], "controls": [], "variants": variants}
    baseline, candidate = heartbeat_wire("baseline"), heartbeat_wire("candidate")
    controls = []
    for name, loss, expected in _HEARTBEAT_CONTROLS:
        observed = heartbeat_comparison(baseline, heartbeat_wire("baseline", loss=loss))
        controls.append({"control": name, "expected": expected, "observed": observed, "passed": observed == expected})
    trusted = all(control["passed"] for control in controls)
    return {
        "status": heartbeat_comparison(baseline, candidate) if trusted else "untested",
        "arms": [{"variant": VARIANTS[0].name, "arm": name, **arm.to_report()}
                 for name, arm in (("baseline", baseline), ("candidate", candidate))],
        "controls": controls,
        "variants": variants,
    }


def _lib_closure_bytes() -> int:
    probe = """
import sys
from pathlib import Path
sys.path.insert(0, ".")
from scripts.qa_startup_rehearsal import ROOT
files = {Path(m.__file__).resolve() for m in sys.modules.values() if getattr(m, "__file__", None)}
print(sum(path.stat().st_size for path in files if path.is_relative_to(ROOT / "lib")))
"""
    return int(subprocess.check_output([sys.executable, "-I", "-c", probe], cwd=ROOT))


def measure_sizes(runners: Sequence[str] = CLOUD_RUNNERS) -> tuple[TemplateSizes, ...]:
    from lib.qa_runners._claude_cloud_exec import LAUNCH_ARGUMENT_CAP

    spec_path = Path("/tmp/qa-startup/spec.json")
    urls = {phase: f"https://uploads.rehearsal.invalid/receipt/{phase}" for phase in STARTUP_PHASES}
    spec_bytes = len(_spec_payload(anchor_facts(), Path("/repo"), Path(WORKTREE), spec_path.parent, urls,
                                   _ANCHOR_NOW.timestamp() + 1800))
    lib_bytes = _lib_closure_bytes()
    bundle_bytes = spec_bytes + Path(__file__).stat().st_size + lib_bytes
    sizes = []
    for variant in (v for v in VARIANTS if v.runner in runners):
        runner = variant.runner
        facts = anchor_facts(runner=runner, heartbeat=variant.heartbeat != "omitted-for-size")
        baseline = render_qa_brief(facts, runner)
        candidate = render_candidate_brief(facts, runner, spec_path=spec_path)
        base_startup = baseline[baseline.index("## Exact commit\n"):baseline.index("\n\n## Driving\n")]
        boot_block = _fenced_blocks(_sections(baseline)["Boot"])[0]
        cand_startup = candidate[candidate.index("## Startup\n"):candidate.index("\n\n## Driving\n")]
        base_bytes, cand_bytes = len(baseline.encode()), len(candidate.encode())
        cap = LAUNCH_ARGUMENT_CAP - 1 if runner == "claude-cloud" else None
        delivery = tuple(
            DeliveryMode(mode, prompt, staged, prompt + staged, None if cap is None else cap - prompt)
            for mode, prompt, staged in (
                ("brief-only", base_bytes, 0),
                ("in-base-repo", cand_bytes, spec_bytes),
                ("image-pinned", cand_bytes, bundle_bytes),
                ("inline", cand_bytes + bundle_bytes, 0),
            )
        )
        sizes.append(TemplateSizes(
            runner=runner, variant=variant.name, heartbeat=variant.heartbeat,
            baseline_startup_bytes=len(base_startup.encode()), baseline_startup_lines=len(base_startup.splitlines()),
            baseline_startup_actions=len(_fenced_blocks(base_startup)),
            baseline_boot_bytes=len(boot_block.encode()), baseline_boot_lines=len(boot_block.splitlines()),
            baseline_brief_bytes=base_bytes,
            candidate_startup_bytes=len(cand_startup.encode()), candidate_startup_lines=len(cand_startup.splitlines()),
            candidate_startup_actions=len(_fenced_blocks(cand_startup)), candidate_brief_bytes=cand_bytes,
            lib_closure_bytes=lib_bytes, launch_cap=cap, delivery=delivery,
        ))
    return tuple(sizes)


def build_comparison_report(parities: Sequence[CaseParity], sizes: Sequence[TemplateSizes]) -> ComparisonReport:
    checked: list[CaseParity] = []
    for p in parities:
        if p.diffs:
            checked.append(p)
            continue
        case = CASES.get(p.case)
        extra = (f"case: unknown comparison case {p.case!r}",) if case is None else _parity_diffs(p.baseline, p.candidate, case=case)
        checked.append(replace(p, diffs=extra) if extra else p)
    diffs = tuple({"case": p.case, "runner": p.runner, "diffs": list(p.diffs)} for p in checked if not p.match)
    divergences = tuple(
        {"case": p.case, "runner": p.runner, "attr": attr, "baseline": _plain(getattr(p.baseline, attr)),
         "candidate": _plain(getattr(p.candidate, attr)), "reason": case.divergence}
        for p in checked if (case := CASES.get(p.case)) is not None and case.divergence is not None
        for attr in _PARITY_ATTRS if getattr(p.baseline, attr) != getattr(p.candidate, attr)
    )
    recommendation: Literal["go", "no-go"] = "go" if checked and not diffs else "no-go"
    return ComparisonReport(recommendation, tuple(checked), diffs, tuple(sizes), _INTEGRATION_CONCERNS, _SIZE_NOTE,
                            divergences)


def _plain(value: object) -> Any:
    return json.loads(json.dumps(value, default=asdict))


def compare(runners: Sequence[str] = CLOUD_RUNNERS, cases: Sequence[str] | None = None) -> ComparisonReport:
    selected = tuple(CASES) if cases is None else tuple(cases)
    parities = tuple(compare_case(case_name, runner) for case_name in selected for runner in runners)
    return build_comparison_report(parities, measure_sizes(runners))


def run_trials(runners: Sequence[str], cases: Sequence[str], trials: int) -> tuple[ComparisonReport, ...]:
    sizes = measure_sizes(runners)
    return tuple(
        build_comparison_report([compare_case(case, runner) for case in cases for runner in runners], sizes)
        for _ in range(trials)
    )


_DIFF_NAMES = {
    prefix + attr
    for prefix in ("", "baseline.", "candidate.")
    for attr in (*_PARITY_ATTRS, "boot", "overlapped", "setup_line", "interrupted_line", "untrusted", "case")
}
_AGENT_FIELDS = (
    "runner", "variant", "heartbeat", "baseline_startup_bytes", "baseline_startup_lines", "baseline_startup_actions",
    "baseline_boot_bytes", "baseline_boot_lines", "baseline_brief_bytes",
    "candidate_startup_bytes", "candidate_startup_lines", "candidate_startup_actions", "candidate_brief_bytes",
)


def _differing(row: CaseParity) -> list[str]:
    names = (diff.partition(":")[0] for diff in row.diffs)
    return sorted({name if name in _DIFF_NAMES else "other" for name in names})


def redacted_report(
    trials: Sequence[ComparisonReport], heartbeat: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    first = trials[0]
    divergences = dict.fromkeys(
        (d["case"], d["runner"], d["attr"]) for trial in trials for d in trial.divergences
    )
    diverged = {(case, runner) for case, runner, _ in divergences}
    cases = []
    for rows in zip(*(trial.parities for trial in trials), strict=True):
        passed = all(row.match for row in rows)
        cases.append({
            "case": rows[0].case, "runner": rows[0].runner, "passed": passed,
            "parity": passed and (rows[0].case, rows[0].runner) not in diverged,
            "trials": [{"match": row.match, "differing": _differing(row)} for row in rows],
        })
    return {
        "recommendation": "go" if all(trial.recommendation == "go" for trial in trials) else "no-go",
        "cases": cases,
        "divergences": [
            {"case": case, "runner": runner, "attr": attr, "reason": CASES[case].divergence}
            for case, runner, attr in divergences
        ],
        "agent_facing": [{key: getattr(size, key) for key in _AGENT_FIELDS} for size in first.sizes],
        "delivery": [
            {"runner": size.runner, "variant": size.variant, "heartbeat": size.heartbeat,
             "launch_cap": size.launch_cap, "lib_closure_bytes": size.lib_closure_bytes,
             "modes": [asdict(mode) for mode in size.delivery]}
            for size in first.sizes
        ],
        "timing": _timing([row for trial in trials for row in trial.parities]),
        "risks": [asdict(risk) for risk in first.risks],
        "integration_concerns": list(first.integration_concerns),
        "size_note": first.size_note,
        "capabilities": {"heartbeat": dict(heartbeat) if heartbeat is not None else
                         {"status": "untested", "arms": [], "controls": [], "variants": []}},
    }


def render_report(report: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(report, indent=2, sort_keys=True)

    def fields(row: dict[str, Any]) -> str:
        return " ".join(f"{key}={value}" for key, value in row.items())

    lines = [f"recommendation: {report['recommendation']}"]
    for name, capability in report.get("capabilities", {}).items():
        lines.append(f"capability: {name} status={capability['status']}")
        lines.extend(f"capability_variant: {fields(row)}" for row in capability["variants"])
        for row in capability["arms"]:
            lines.append(f"capability_arm: variant={row['variant']} arm={row['arm']} "
                         f"covered={','.join(row['covered']) or 'none'} missing={','.join(row['missing']) or 'none'} "
                         f"result_delivered={row['result_delivered']}")
        lines.extend(f"capability_control: {fields(row)}" for row in capability["controls"])
    for case in report["cases"]:
        lines.append(f"case: {case['case']} runner={case['runner']} passed={case['passed']} parity={case['parity']}")
        for i, trial in enumerate(case["trials"], 1):
            differing = ", ".join(trial["differing"]) or "none"
            lines.append(f"trial: {i} match={trial['match']} differing={differing}")
    lines.extend(f"divergence: {fields(row)}" for row in report["divergences"])
    lines.extend(f"agent_facing: {fields(row)}" for row in report["agent_facing"])
    for row in report["delivery"]:
        lines.append(f"delivery: {row['runner']} variant={row['variant']} heartbeat={row['heartbeat']} "
                     f"launch_cap={row['launch_cap']} "
                     f"lib_closure_bytes={row['lib_closure_bytes']}")
        lines.extend(f"mode: {fields(mode)}" for mode in row["modes"])
    for arm, summary in report["timing"].items():
        lines.append(f"timing: {arm} seconds {fields(summary) if summary else 'unavailable'}")
    lines.extend(f"risk: {fields(risk)}" for risk in report["risks"])
    lines.extend(f"integration_concern: {note}" for note in report["integration_concerns"])
    lines.append(f"size_note: {report['size_note']}")
    return "\n".join(lines)


def _report_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        items = value.values() if isinstance(value, dict) else value
        for item in items:
            yield from _report_strings(item)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("startup").add_argument("--spec", required=True, type=Path)
    compare_parser = subparsers.add_parser("compare")
    run_parser = subparsers.add_parser("run", help="repeat offline comparisons and print a redacted report")
    for command in (compare_parser, run_parser):
        command.add_argument("--runners", nargs="+", default=list(CLOUD_RUNNERS), choices=list(CLOUD_RUNNERS))
        command.add_argument("--cases", nargs="+", default=list(CASES), choices=list(CASES))
    run_parser.add_argument("--format", choices=("json", "text"), default="json")
    run_parser.add_argument("--trials", type=int, default=1)

    args = parser.parse_args(argv)
    if args.command == "run":
        if args.trials < 1:
            run_parser.error("--trials must be positive")
        redacted = redacted_report(run_trials(args.runners, args.cases, args.trials), measure_heartbeat(args.runners))
        text = render_report(redacted, args.format) + "\n"
        raw = "\n".join(_report_strings(redacted))
        categories = sorted(set(validate_report_hygiene(text)) | set(validate_report_hygiene(raw)))
        if categories:
            print(f"report withheld: hygiene {', '.join(categories)}", file=sys.stderr)
            return 2
        sys.stdout.write(text)
        return 0 if redacted["recommendation"] == "go" else 1

    if args.command == "compare":
        report = compare(runners=args.runners, cases=args.cases)
        print(json.dumps(report.to_dict(), indent=2))
        return 0 if report.recommendation == "go" else 1

    try:
        spec = StartupSpec.load(args.spec)
    except (ValueError, OSError) as exc:
        result = StartupOutcome("BLOCKED", "setup", "spec", detail=str(exc))
    else:
        listen = os.environ.get(LISTEN_FD_ENV)
        if listen is not None:
            spec = replace(spec, listen_fd=int(listen))
        result = run_candidate_startup(spec)
    print(json.dumps(result.to_dict()))
    if result.status == "BLOCKED":
        print(f"BLOCKED failure_class=setup stage={result.stage}: {result.detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
