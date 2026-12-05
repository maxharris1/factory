from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import socket
import struct
import time
from types import TracebackType
from typing import Any, NamedTuple, NoReturn
from urllib.parse import SplitResult, urlsplit

MAX_MESSAGE = 16 * 1024 * 1024
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WEBSOCKET_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CONTINUATION, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class ConnectionClosed(OSError):
    pass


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
