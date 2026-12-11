from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import select
import socket
import struct
import threading
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any, NamedTuple, NoReturn
from urllib.parse import SplitResult, urlsplit

from lib.telemetry import (
    TASK_TEXT_LIMIT, Log, ReplayTarget, Scrubber, _publish_fd, _shared_job_dir, scrub_browser_detail, scrub_url,
)

MAX_MESSAGE = 16 * 1024 * 1024
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WEBSOCKET_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CONTINUATION, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
FRAME_CAP = 30 * 1024 * 1024
_FRAME_NAME = re.compile(r"\d+\.jpg")


class ConnectionClosed(OSError):
    pass


class FrameEntry(NamedTuple):
    seq: int
    size: int
    key_moment: bool


class FrameHeader(NamedTuple):
    fin: bool
    opcode: int
    length: int
    payload_start: int


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode() + WEBSOCKET_GUID).digest()).decode()


def _mask(key: bytes, data: bytes) -> bytes:
    size = len(data)
    pad = int.from_bytes((key * (size // 4 + 1))[:size], "big")
    return (int.from_bytes(data, "big") ^ pad).to_bytes(size, "big")


def encode_frame(opcode: int, payload: bytes) -> bytes:
    size = len(payload)
    if size < 126:
        header = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
    elif size < 1 << 16:
        header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
    key = os.urandom(4)
    return header + key + _mask(key, payload)


def _frame_header(buf: bytearray) -> FrameHeader | None:
    if len(buf) < 2:
        return None
    length, start = buf[1] & 0x7F, 2
    if length == 126:
        if len(buf) < 4:
            return None
        (length,), start = struct.unpack_from("!H", buf, 2), 4
    elif length == 127:
        if len(buf) < 10:
            return None
        (length,), start = struct.unpack_from("!Q", buf, 2), 10
    return FrameHeader(bool(buf[0] & 0x80), buf[0] & 0x0F, length, start)


class CdpSocket:
    def __init__(self, endpoint: str, timeout: float = 10.0) -> None:
        url = urlsplit(endpoint)
        if url.scheme != "ws" or url.hostname not in LOCAL_HOSTS:
            raise ValueError(f"CDP endpoint must be ws:// on a loopback host, got {endpoint!r}")
        port = url.port or 80
        self._buf = bytearray()
        self._fragments = bytearray()
        self._next_id = 1
        self._closed = False
        self._sock = socket.create_connection((url.hostname, port), timeout=timeout)
        try:
            self._handshake(url, port)
        except BaseException:
            self._sock.close()
            raise

    def _handshake(self, url: SplitResult, port: int) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        host = f"[{url.hostname}]" if ":" in str(url.hostname) else url.hostname
        target = (url.path or "/") + (f"?{url.query}" if url.query else "")
        self._sock.sendall(
            f"GET {target} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk or len(self._buf) > 65536:
                raise ConnectionError("WebSocket handshake ended without a complete response")
            self._buf += chunk
        head, _, rest = bytes(self._buf).partition(b"\r\n\r\n")
        self._buf = bytearray(rest)
        status, *lines = head.decode("latin-1").split("\r\n")
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
        if status.split(" ")[1:2] != ["101"] or headers.get("sec-websocket-accept") != accept_key(key):
            raise ConnectionError(f"WebSocket handshake refused: {status!r}")

    def call(self, method: str, params: dict[str, Any] | None = None) -> int:
        message_id = self._next_id
        self._next_id += 1
        self._send(TEXT, json.dumps({"id": message_id, "method": method, "params": params or {}}).encode())
        return message_id

    def recv(self, timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while True:
            if self._closed:
                raise ConnectionClosed("CDP socket is closed")
            message = self._next_message()
            if message is not None:
                return json.loads(message)
            if not select.select([self._sock], [], [], max(0.0, deadline - time.monotonic()))[0]:
                return None
            chunk = self._sock.recv(65536)
            if not chunk:
                self.close()
                raise ConnectionClosed("peer dropped the connection without a close frame")
            self._buf += chunk

    def _next_message(self) -> bytes | None:
        while (header := _frame_header(self._buf)) is not None:
            fin, opcode, length, start = header
            if self._buf[1] & 0x80:
                self._fail(1002, "server sent a masked frame")
            if length + (len(self._fragments) if opcode == CONTINUATION else 0) > MAX_MESSAGE:
                self._fail(1009, f"message over {MAX_MESSAGE} bytes")
            if len(self._buf) < start + length:
                return None
            payload = bytes(self._buf[start:start + length])
            del self._buf[:start + length]
            if opcode == PING:
                self._send(PONG, payload)
            elif opcode == CLOSE:
                self._close_with(payload[:2])
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                raise ConnectionClosed(f"peer closed the connection with code {code}")
            elif opcode in (TEXT, BINARY, CONTINUATION):
                if opcode != CONTINUATION:
                    self._fragments.clear()
                self._fragments += payload
                if fin:
                    message = bytes(self._fragments)
                    self._fragments.clear()
                    return message
        return None

    def _send(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise ConnectionClosed("CDP socket is closed")
        if len(payload) > MAX_MESSAGE:
            self._fail(1009, f"outbound message over {MAX_MESSAGE} bytes")
        self._sock.sendall(encode_frame(opcode, payload))

    def _fail(self, code: int, reason: str) -> NoReturn:
        self._close_with(struct.pack("!H", code))
        raise ConnectionClosed(reason)

    def _close_with(self, payload: bytes) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.sendall(encode_frame(CLOSE, payload))
        except OSError:
            pass
        self._sock.close()

    def close(self) -> None:
        self._close_with(struct.pack("!H", 1000))

    def __enter__(self) -> CdpSocket:
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> None:
        self.close()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if not written:
            raise OSError("short frame store write")
        view = view[written:]


class FrameStore:
    def __init__(
        self, target: ReplayTarget, scrub: Scrubber, log: Log, cap: int = FRAME_CAP, *, resume: bool = False,
    ) -> None:
        self.scrub = scrub
        self.log = log
        self.cap = cap
        self.browser = target.directory / "browser"
        self.frames = self.browser / "frames"
        self.available = False
        self._fd = -1
        self._gid = -1
        self._seq = 0
        self._ring: list[FrameEntry] = []
        self._total = 0
        self._last_sha = b""
        if target.refused is not None:
            log(f"browser: frame store off ({target.refused})")
            return
        try:
            if target.shared_root is None:
                target.directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                for directory in (target.directory, self.browser, self.frames):
                    directory.mkdir(mode=0o700, exist_ok=True)
                self._gid = self.browser.stat().st_gid
            else:
                self._gid = _shared_job_dir(target.shared_root, target.directory, subdirs=("browser", "frames"))
            self._fd = os.open(self.browser / "timeline.jsonl",
                               os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            _publish_fd(self._fd, self._gid, truncate=not resume)
            if resume:
                self._resume()
            else:
                with os.scandir(self.frames) as entries:
                    for entry in entries:
                        if _FRAME_NAME.fullmatch(entry.name):
                            os.unlink(entry.path)
            self.available = True
        except OSError as exc:
            self._fail(exc)

    def add(
        self, data: bytes, ts: float, url: str, title: str, action: str, key_moment: bool, detail: str | None = None,
    ) -> str | None:
        if not self.available:
            return None
        try:
            sha = hashlib.sha256(data).digest()
            if sha == self._last_sha:
                if not key_moment:
                    return None
                seq = self._seq
                self._ring = [entry._replace(key_moment=True) if entry.seq == seq else entry for entry in self._ring]
            elif len(data) + (0 if key_moment else self._key_bytes()) > self.cap:
                return None
            else:
                seq = self._seq + 1
                self._evict(self.cap - len(data))
                path = self.frames / f"{seq:06d}.jpg"
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                try:
                    _write_all(fd, data)
                    _publish_fd(fd, self._gid)
                except OSError:
                    path.unlink(missing_ok=True)
                    raise
                finally:
                    os.close(fd)
                self._seq, self._last_sha = seq, sha
                self._ring.append(FrameEntry(seq, len(data), key_moment))
                self._total += len(data)
            record = {
                "frame_id": f"{seq:06d}", "ts": ts, "url": scrub_url(self.scrub, url),
                "title": self.scrub(title, TASK_TEXT_LIMIT), "action": action, "key_moment": bool(key_moment),
            }
            if scrubbed := scrub_browser_detail(self.scrub, detail):
                record["detail"] = scrubbed
            _write_all(self._fd, (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", errors="replace"))
            return record["frame_id"]
        except OSError as exc:
            self._fail(exc)
            return None

    def _resume(self) -> None:
        keys: set[int] = set()
        fd = os.open(self.browser / "timeline.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as timeline:
            for line in timeline:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                frame_id = record.get("frame_id") if isinstance(record, dict) else None
                if isinstance(frame_id, str) and frame_id.isdigit():
                    self._seq = max(self._seq, int(frame_id))
                    if record.get("key_moment") is True:
                        keys.add(int(frame_id))
        with os.scandir(self.frames) as entries:
            found = sorted(
                (int(entry.name[:-4]), entry.stat(follow_symlinks=False).st_size)
                for entry in entries if _FRAME_NAME.fullmatch(entry.name)
            )
        self._ring = [FrameEntry(seq, size, seq in keys) for seq, size in found]
        self._total = sum(size for _, size in found)
        self._seq = max([self._seq, *(seq for seq, _ in found)])

    def _key_bytes(self) -> int:
        return sum(entry.size for entry in self._ring if entry.key_moment)

    def _evict(self, room: int) -> None:
        while self._total > room:
            victim = next((entry for entry in self._ring if not entry.key_moment), self._ring[0])
            os.unlink(self.frames / f"{victim.seq:06d}.jpg")
            self._ring.remove(victim)
            self._total -= victim.size

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1

    def _fail(self, exc: OSError) -> None:
        self.available = False
        self.close()
        self.log(f"browser: frame store off ({type(exc).__name__}: {exc.strerror or exc})")


FRAME_INTERVAL = 0.5
CLICK_BINDING = "__orchBrowserClick"
CLICK_LISTENER = (
    "(() => { if (window.__orchClickInstalled) return; window.__orchClickInstalled = true; "
    f'addEventListener("click", () => {CLICK_BINDING}(""), {{capture: true, passive: true}}); }})()'
)
SCREENCAST = {"format": "jpeg", "quality": 65}
ALLOWED_METHODS = frozenset({
    "Page.enable", "Page.startScreencast", "Page.screencastFrameAck", "Page.stopScreencast", "Runtime.enable",
    "Log.enable", "Target.setDiscoverTargets", "Runtime.addBinding", "Page.addScriptToEvaluateOnNewDocument",
    "Runtime.evaluate",
})


class Capture(NamedTuple):
    data: bytes
    url: str
    title: str


def _first_line(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return next((line for line in value.splitlines() if line.strip()), None)


def _exception_detail(params: dict[str, Any]) -> str | None:
    details = params.get("exceptionDetails")
    if not isinstance(details, dict):
        return None
    exception = details.get("exception")
    exception = exception if isinstance(exception, dict) else {}
    return _first_line(exception.get("description")) or _first_line(exception.get("value")) or _first_line(
        details.get("text"))


class BrowserStreamRecorder:
    def __init__(self, endpoint: str, store: FrameStore,
                 on_frame: Callable[[str, str, str, bool, str | None], None],
                 clock: Callable[[], float] = time.time, *, connect: Callable[[str], CdpSocket] = CdpSocket) -> None:
        self.endpoint = endpoint
        self.target_id = urlsplit(endpoint).path.rstrip("/").rsplit("/", 1)[-1]
        self.store = store
        self.on_frame = on_frame
        self.clock = clock
        self.connect = connect
        self.transport: CdpSocket | None = None
        self.url = ""
        self.title = ""
        self._latest: Capture | None = None
        self._pending: Capture | None = None
        self._shown: Capture | None = None
        self._marks: list[tuple[str, str | None]] = []
        self._last_frame_id: str | None = None
        self._last_write: float | None = None
        self._stopped = threading.Event()
        self._handlers: dict[str, Callable[[dict[str, Any]], None]] = {
            "Page.screencastFrame": self._on_frame,
            "Target.targetInfoChanged": self._on_target,
            "Target.targetCreated": self._on_target,
            "Page.frameNavigated":
                lambda params: None if params.get("frame", {}).get("parentId") else self.mark("navigation"),
            "Runtime.bindingCalled": lambda params: self.mark("click") if params.get("name") == CLICK_BINDING else None,
            "Runtime.exceptionThrown": lambda params: self.mark("error", _exception_detail(params)),
            "Log.entryAdded": self._on_log_entry,
        }

    def _send(self, method: str, params: dict[str, Any] | None = None) -> int:
        if method not in ALLOWED_METHODS:
            raise ValueError(f"CDP method {method!r} is not on the watch-only allowlist")
        assert self.transport is not None
        return self.transport.call(method, params)

    def start(self) -> None:
        self.transport = self.connect(self.endpoint)
        for method, params in (
            ("Page.enable", None), ("Runtime.enable", None), ("Log.enable", None),
            ("Target.setDiscoverTargets", {"discover": True}), ("Runtime.addBinding", {"name": CLICK_BINDING}),
            ("Page.addScriptToEvaluateOnNewDocument", {"source": CLICK_LISTENER}),
            ("Runtime.evaluate", {"expression": CLICK_LISTENER}), ("Page.startScreencast", SCREENCAST),
        ):
            self._send(method, params)

    def run(self) -> None:
        assert self.transport is not None
        try:
            while not self._stopped.is_set():
                message = self.transport.recv(self._wait())
                if message is not None and "id" not in message:
                    handler = self._handlers.get(message.get("method", ""))
                    if handler is not None:
                        handler(message.get("params", {}))
                self._flush()
        except (OSError, ValueError):
            pass
        finally:
            for finish in (lambda: self._send("Page.stopScreencast"), self.transport.close):
                try:
                    finish()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stopped.set()

    def mark(self, action: str, detail: str | None = None) -> None:
        self._marks.append((action, scrub_browser_detail(self.store.scrub, detail)))
        latest = self._latest
        if latest is not None and self._shown is not None and latest.data == self._shown.data:
            self._pending = None
            self._publish(latest, self.clock())
        else:
            self._pending = self._pending or self._latest
            self._flush()

    def _on_frame(self, params: dict[str, Any]) -> None:
        self._send("Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
        self._latest = self._pending = Capture(base64.b64decode(params.get("data", "")), self.url, self.title)

    def _on_log_entry(self, params: dict[str, Any]) -> None:
        entry = params.get("entry")
        if isinstance(entry, dict) and entry.get("level") == "error":
            self.mark("error", entry.get("text"))

    def _on_target(self, params: dict[str, Any]) -> None:
        info = params.get("targetInfo", {})
        if info.get("targetId") == self.target_id:
            self.url, self.title = info.get("url", self.url), info.get("title", self.title)

    def _wait(self) -> float:
        if self._pending is None:
            return FRAME_INTERVAL
        if self._last_write is None:
            return 0.0
        return max(0.0, min(FRAME_INTERVAL, self._last_write + FRAME_INTERVAL - self.clock()))

    def _flush(self) -> None:
        now = self.clock()
        if self._pending is None or (self._last_write is not None and now - self._last_write < FRAME_INTERVAL):
            return
        capture, self._pending = self._pending, None
        self._publish(capture, now)

    def _publish(self, capture: Capture, now: float) -> None:
        marks, self._marks = self._marks, []
        for action, detail, key in [(*mark, True) for mark in marks] or [("frame", None, False)]:
            frame_id = self.store.add(capture.data, now, capture.url, capture.title, action, key, detail)
            if frame_id is None:
                continue
            if frame_id != self._last_frame_id:
                self._last_frame_id, self._last_write = frame_id, now
            self._shown = capture
            self.on_frame(frame_id, capture.url, action, key, detail)
