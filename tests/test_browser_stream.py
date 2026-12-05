from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any, NamedTuple

import pytest

from lib.browser_stream import MAX_MESSAGE, CdpSocket, ConnectionClosed

TEXT, CONTINUATION, CLOSE, PING, PONG = 0x1, 0x0, 0x8, 0x9, 0xA


def upgrade(key: str, accept: str | None = None, status: str = "101 Switching Protocols") -> bytes:
    expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    return (f"HTTP/1.1 {status}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept or expected}\r\n\r\n").encode()


def frame(opcode: int, payload: bytes = b"", fin: bool = True, length: int | None = None) -> bytes:
    size = len(payload) if length is None else length
    first = (0x80 if fin else 0) | opcode
    if size < 126:
        return struct.pack("!BB", first, size) + payload
    if size < 1 << 16:
        return struct.pack("!BBH", first, 126, size) + payload
    return struct.pack("!BBQ", first, 127, size) + payload


def exact(conn: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        assert chunk, "client hung up mid-frame"
        data += chunk
    return data


class ClientFrame(NamedTuple):
    opcode: int
    length_marker: int
    payload: bytes


def read_frame(conn: socket.socket) -> ClientFrame:
    first, second = exact(conn, 2)
    assert first & 0x80, "client frames carry FIN"
    assert second & 0x80, "client frames are masked"
    marker = size = second & 0x7F
    if marker == 126:
        (size,) = struct.unpack("!H", exact(conn, 2))
    elif marker == 127:
        (size,) = struct.unpack("!Q", exact(conn, 8))
    key = exact(conn, 4)
    return ClientFrame(first & 0x0F, marker, bytes(byte ^ key[i % 4] for i, byte in enumerate(exact(conn, size))))


class Peer:
    def __init__(self, script: Callable[[socket.socket], Any], reply: Callable[[str], bytes]) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(2)
        self.url = f"ws://127.0.0.1:{self.listener.getsockname()[1]}/devtools/page/1"
        self.result: Any = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(script, reply), daemon=True)
        self.thread.start()

    def _run(self, script: Callable[[socket.socket], Any], reply: Callable[[str], bytes]) -> None:
        try:
            conn, _ = self.listener.accept()
            with conn:
                conn.settimeout(2)
                head = b""
                while b"\r\n\r\n" not in head:
                    head += conn.recv(4096)
                match = re.search(rb"Sec-WebSocket-Key: (\S+)", head)
                assert match, head
                conn.sendall(reply(match[1].decode()))
                self.result = script(conn)
        except BaseException as exc:
            self.error = exc

    def finish(self) -> Any:
        self.thread.join(3)
        assert not self.thread.is_alive(), "peer thread still running"
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def serve():
    peers: list[Peer] = []

    def start(script: Callable[[socket.socket], Any], reply: Callable[[str], bytes] = upgrade) -> Peer:
        peers.append(Peer(script, reply))
        return peers[-1]

    yield start
    for peer in peers:
        peer.thread.join(3)
        peer.listener.close()


def test_bytes_sent_with_the_upgrade_are_kept_and_close_sends_1000(serve):
    peer = serve(read_frame, lambda key: upgrade(key) + frame(TEXT, b'{"method": "Ready"}'))
    with CdpSocket(peer.url) as cdp:
        assert cdp.recv(1) == {"method": "Ready"}
    assert peer.finish() == (CLOSE, 2, struct.pack("!H", 1000))


@pytest.mark.parametrize("reply", [
    lambda key: upgrade(key, accept=base64.b64encode(b"x" * 20).decode()),
    lambda key: upgrade(key, status="200 OK"),
])
def test_handshake_without_a_valid_upgrade_is_refused(serve, reply):
    peer = serve(lambda conn: None, reply)
    with pytest.raises(ConnectionError, match="refused"):
        CdpSocket(peer.url)
    peer.finish()


def echo_responses(count: int) -> Callable[[socket.socket], list[int]]:
    def script(conn: socket.socket) -> list[int]:
        markers = []
        for _ in range(count):
            opcode, marker, payload = read_frame(conn)
            assert opcode == TEXT
            markers.append(marker)
            request = json.loads(payload)
            conn.sendall(frame(TEXT, json.dumps({"id": request["id"], "result": request}).encode()))
        read_frame(conn)
        return markers
    return script


def test_call_numbers_requests_and_responses_round_trip(serve):
    peer = serve(echo_responses(2))
    with CdpSocket(peer.url) as cdp:
        assert [cdp.call("Page.enable"), cdp.call("Runtime.evaluate", {"expression": "1+1"})] == [1, 2]
        assert cdp.recv(1) == {"id": 1, "result": {"id": 1, "method": "Page.enable", "params": {}}}
        assert cdp.recv(1) == {"id": 2, "result": {"id": 2, "method": "Runtime.evaluate",
                                                   "params": {"expression": "1+1"}}}
    peer.finish()


def test_16_and_64_bit_lengths_both_ways(serve):
    peer = serve(echo_responses(2))
    medium, large = "m" * 300, "L" * 70_000
    with CdpSocket(peer.url) as cdp:
        cdp.call("Medium", {"data": medium})
        cdp.call("Large", {"data": large})
        assert cdp.recv(1)["result"]["params"]["data"] == medium
        assert cdp.recv(1)["result"]["params"]["data"] == large
    assert peer.finish() == [126, 127]


def test_fragments_reassemble_around_an_answered_ping(serve):
    def script(conn: socket.socket) -> ClientFrame:
        conn.sendall(frame(TEXT, b'{"method": ', fin=False) + frame(PING, b"are you there")
                     + frame(CONTINUATION, b'"Page.frame', fin=False) + frame(CONTINUATION, b'Navigated"}'))
        pong = read_frame(conn)
        read_frame(conn)
        return pong

    peer = serve(script)
    with CdpSocket(peer.url) as cdp:
        assert cdp.recv(1) == {"method": "Page.frameNavigated"}
    assert peer.finish() == (PONG, 13, b"are you there")


def test_server_close_is_echoed_and_raises(serve):
    def script(conn: socket.socket) -> ClientFrame:
        conn.sendall(frame(CLOSE, struct.pack("!H", 1001) + b"going away"))
        return read_frame(conn)

    peer = serve(script)
    cdp = CdpSocket(peer.url)
    with pytest.raises(ConnectionClosed):
        cdp.recv(1)
    assert peer.finish() == (CLOSE, 2, struct.pack("!H", 1001))
    with pytest.raises(ConnectionClosed):
        cdp.call("Page.enable")
    cdp.close()


@pytest.mark.parametrize("oversize", [
    frame(TEXT, length=MAX_MESSAGE + 1),
    frame(TEXT, b"x" * 10, fin=False) + frame(CONTINUATION, length=MAX_MESSAGE - 9),
], ids=["declared-length", "fragment-total"])
def test_oversize_message_is_refused_with_1009(serve, oversize):
    def script(conn: socket.socket) -> ClientFrame:
        conn.sendall(oversize)
        return read_frame(conn)

    peer = serve(script)
    cdp = CdpSocket(peer.url)
    with pytest.raises(ConnectionClosed):
        cdp.recv(1)
    assert peer.finish() == (CLOSE, 2, struct.pack("!H", 1009))


def sized_call(size: int) -> tuple[str, dict[str, str]]:
    overhead = len(json.dumps({"id": 1, "method": "Big", "params": {"data": ""}}).encode())
    return "Big", {"data": "x" * (size - overhead)}


def frame_header(conn: socket.socket) -> tuple[int, int]:
    first, second = exact(conn, 2)
    size = second & 0x7F
    if size == 126:
        (size,) = struct.unpack("!H", exact(conn, 2))
    elif size == 127:
        (size,) = struct.unpack("!Q", exact(conn, 8))
    exact(conn, 4)
    return first & 0x0F, size


def test_outbound_message_at_the_cap_is_sent(serve):
    def script(conn: socket.socket) -> tuple[int, int]:
        header = frame_header(conn)
        remaining = header[1]
        while remaining:
            chunk = conn.recv(min(remaining, 1 << 20))
            assert chunk, "client hung up mid-frame"
            remaining -= len(chunk)
        read_frame(conn)
        return header

    peer = serve(script)
    with CdpSocket(peer.url) as cdp:
        assert cdp.call(*sized_call(MAX_MESSAGE)) == 1
    assert peer.finish() == (TEXT, MAX_MESSAGE)


def test_outbound_message_over_the_cap_closes_with_1009_before_framing(serve):
    peer = serve(read_frame)
    cdp = CdpSocket(peer.url)
    with pytest.raises(ConnectionClosed, match="over"):
        cdp.call(*sized_call(MAX_MESSAGE + 1))
    assert peer.finish() == (CLOSE, 2, struct.pack("!H", 1009))
    with pytest.raises(ConnectionClosed):
        cdp.call("Page.enable")


def test_recv_times_out_to_none_and_keeps_a_partial_frame(serve):
    message = frame(TEXT, b'{"method": "Late"}')

    def script(conn: socket.socket) -> None:
        conn.sendall(message[:5])
        read_frame(conn)
        conn.sendall(message[5:])
        read_frame(conn)

    peer = serve(script)
    with CdpSocket(peer.url) as cdp:
        assert cdp.recv(0.05) is None
        cdp.call("Go")
        assert cdp.recv(1) == {"method": "Late"}
    peer.finish()


@pytest.fixture
def connections(monkeypatch):
    attempts: list[tuple[str, int]] = []

    def record(address: tuple[str, int], timeout: float) -> socket.socket:
        attempts.append(address)
        raise ConnectionRefusedError("test stops here")

    monkeypatch.setattr(socket, "create_connection", record)
    return attempts


@pytest.mark.parametrize("endpoint", [
    "wss://127.0.0.1:9222/devtools/browser/1",
    "http://127.0.0.1:9222/json",
    "ws://example.com:9222/",
    "ws://127.0.0.2:9222/",
    "ws://0.0.0.0:9222/",
    "ws://localhost.evil.com/",
    "ws://localhost@evil.com/",
    "ws://evil.com#@localhost/",
    "ws://[::2]:9222/",
    "ws:///devtools",
])
def test_non_local_endpoints_are_refused_before_connecting(connections, endpoint):
    with pytest.raises(ValueError):
        CdpSocket(endpoint)
    assert connections == []


@pytest.mark.parametrize(("endpoint", "host"), [
    ("ws://127.0.0.1:9222/devtools/browser/1", "127.0.0.1"),
    ("ws://localhost:9222/", "localhost"),
    ("ws://[::1]:9222/", "::1"),
])
def test_loopback_endpoints_reach_connect(connections, endpoint, host):
    with pytest.raises(ConnectionRefusedError):
        CdpSocket(endpoint)
    assert connections == [(host, 9222)]
