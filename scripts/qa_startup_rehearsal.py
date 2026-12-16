from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from email import policy
from email.parser import BytesParser
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from types import MappingProxyType
from typing import Any, Literal, Mapping
from urllib.request import Request, urlopen

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.factory_md import QaLane
from lib.qa_storage import STARTUP_PHASES, STARTUP_RECEIPT_CAP, check_id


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ObservedReceipt:
    phase: str
    payload: dict[str, Any] | None
    size: int
    accepted: bool
    dropped: bool = False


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
        with urlopen(request, timeout=5) as response:
            return 200 <= response.status < 300
    except (OSError, HTTPException, ValueError):
        return False


def _git(path: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", path, *args], stderr=subprocess.PIPE, text=True).strip()


def _checkout(spec: StartupSpec) -> bool:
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


def run_candidate_startup(spec: StartupSpec) -> StartupOutcome:
    posted = ()
    try:
        spec.startup_dir.mkdir(parents=True, exist_ok=True)
        if _post_receipt(spec, "checkout-start"):
            posted = ("checkout-start",)
        reused = _checkout(spec)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return StartupOutcome("BLOCKED", "setup", "checkout", posted=posted, detail=str(exc))
    if _post_receipt(spec, "checkout"):
        posted += ("checkout",)
    return StartupOutcome("READY", None, "checkout", ("checkout",), reused=reused, posted=posted)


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
