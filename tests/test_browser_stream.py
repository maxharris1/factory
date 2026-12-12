from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import stat
import struct
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from lib import telemetry
from lib.browser_stream import (
    ALLOWED_METHODS,
    CLICK_BINDING,
    CLICK_LISTENER,
    MAX_MESSAGE,
    BrowserStreamRecorder,
    CdpSocket,
    ConnectionClosed,
    FrameStore,
)
from lib.qa_cloud import _BrowserCapture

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


SECRET = "walrusharbor42"
BOT = "claude-bot"
JOB = "job-abc"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _store(target: telemetry.ReplayTarget, log: list[str] | None = None, **kwargs: Any) -> FrameStore:
    scrub = telemetry.Scrubber({"API_TOKEN": SECRET})
    return FrameStore(target, scrub, (log if log is not None else []).append, **kwargs)


def _add(store: FrameStore, data: bytes, *, key_moment: bool = False, url: str = "https://host.example/",
         title: str = "page", ts: float = 1.0) -> str | None:
    return store.add(data, ts, url, title, "click", key_moment)


def _timeline(directory: Path) -> list[dict]:
    return [json.loads(line) for line in (directory / "browser" / "timeline.jsonl").read_text().splitlines()]


def _frames(directory: Path) -> list[str]:
    return sorted(path.name for path in (directory / "browser" / "frames").iterdir())


def test_identical_frames_are_written_once(tmp_path):
    store = _store(telemetry.ReplayTarget(tmp_path / "job"))
    ids = [_add(store, b"same jpeg", ts=float(n)) for n in range(10)]
    assert ids == ["000001"] + [None] * 9
    assert _frames(tmp_path / "job") == ["000001.jpg"]
    assert [record["frame_id"] for record in _timeline(tmp_path / "job")] == ["000001"]


def test_key_moment_on_duplicate_reuses_last_frame(tmp_path):
    store = _store(telemetry.ReplayTarget(tmp_path / "job"))
    _add(store, b"same jpeg", ts=1.0)
    assert _add(store, b"same jpeg", ts=2.0, key_moment=True) == "000001"
    assert _frames(tmp_path / "job") == ["000001.jpg"]
    records = _timeline(tmp_path / "job")
    assert [(r["frame_id"], r["ts"], r["key_moment"]) for r in records] == [("000001", 1.0, False), ("000001", 2.0, True)]


def test_eviction_keeps_key_moments_and_stays_under_cap(tmp_path):
    directory = tmp_path / "job"
    frame = 1000
    store = _store(telemetry.ReplayTarget(directory), cap=3 * frame)

    def disk() -> int:
        return sum(path.stat().st_size for path in (directory / "browser" / "frames").iterdir())

    _add(store, b"a" * frame, key_moment=True)
    _add(store, b"b" * frame)
    _add(store, b"c" * frame)
    _add(store, b"d" * frame)
    assert _frames(directory) == ["000001.jpg", "000003.jpg", "000004.jpg"]
    assert disk() <= 3 * frame
    _add(store, b"e" * frame, key_moment=True)
    assert _frames(directory) == ["000001.jpg", "000004.jpg", "000005.jpg"]
    _add(store, b"f" * frame, key_moment=True)
    assert _frames(directory) == ["000001.jpg", "000005.jpg", "000006.jpg"]
    _add(store, b"g" * frame, key_moment=True)
    assert _frames(directory) == ["000005.jpg", "000006.jpg", "000007.jpg"]
    assert _add(store, b"h" * frame) is None
    assert _frames(directory) == ["000005.jpg", "000006.jpg", "000007.jpg"]
    assert disk() <= 3 * frame


@pytest.mark.parametrize("keys, plain", [([b"a", b"b"], b"c"), ([b"a", b"b", b"c"], b"xyz")])
def test_new_non_key_frame_never_evicts_a_key_moment(tmp_path, keys, plain):
    directory = tmp_path / "job"
    store = _store(telemetry.ReplayTarget(directory), cap=len(b"".join(keys)))
    for data in keys:
        _add(store, data, key_moment=True)
    kept = [f"{seq:06d}.jpg" for seq in range(1, len(keys) + 1)]
    assert _add(store, plain) is None
    assert _frames(directory) == kept
    assert [record["frame_id"] for record in _timeline(directory)] == [name[:6] for name in kept]


def test_dropped_frame_is_not_the_dedupe_target(tmp_path):
    directory = tmp_path / "job"
    store = _store(telemetry.ReplayTarget(directory), cap=2)
    _add(store, b"a", key_moment=True)
    _add(store, b"b", key_moment=True)
    assert _add(store, b"c") is None
    assert _add(store, b"c", key_moment=True) == "000003"
    assert _frames(directory) == ["000002.jpg", "000003.jpg"]
    assert (directory / "browser" / "frames" / "000003.jpg").read_bytes() == b"c"


def test_frame_larger_than_cap_is_dropped(tmp_path):
    store = _store(telemetry.ReplayTarget(tmp_path / "job"), cap=10)
    assert _add(store, b"x" * 11) is None
    assert _frames(tmp_path / "job") == []
    assert _timeline(tmp_path / "job") == []


def test_file_names_modes_and_record_keys(tmp_path):
    directory = tmp_path / "job"
    store = _store(telemetry.ReplayTarget(directory))
    _add(store, b"one")
    _add(store, b"two", key_moment=True)
    store.close()
    names = _frames(directory)
    assert names == ["000001.jpg", "000002.jpg"]
    assert all(re.fullmatch(r"\d{6}\.jpg", name) for name in names)
    assert (directory / "browser" / "frames" / "000002.jpg").read_bytes() == b"two"
    assert {_mode(directory / "browser" / "frames" / name) for name in names} == {0o640}
    assert _mode(directory / "browser" / "timeline.jsonl") == 0o640
    for record in _timeline(directory):
        assert set(record) == {"frame_id", "ts", "url", "title", "action", "key_moment"}
    assert _timeline(directory)[1]["action"] == "click"
    assert _timeline(directory)[1]["key_moment"] is True


def test_url_and_title_are_redacted(tmp_path):
    directory = tmp_path / "job"
    store = _store(telemetry.ReplayTarget(directory))
    _add(store, b"one", url="https://u:p@host.example/a?token=x#f", title=f"login {SECRET} page")
    _add(store, b"two", url="file:///home/x", title="plain")
    first, second = _timeline(directory)
    assert first["url"] == "https://host.example/a"
    assert SECRET not in first["title"] and first["title"].startswith("login ")
    assert second["url"] == "file:"
    assert second["title"] == "plain"


def test_reopen_truncates_timeline_and_removes_numeric_frames(tmp_path):
    directory = tmp_path / "job"
    store = _store(telemetry.ReplayTarget(directory))
    _add(store, b"one")
    _add(store, b"two")
    store.close()
    (directory / "browser" / "frames" / "notes.txt").write_text("keep")
    store = _store(telemetry.ReplayTarget(directory))
    assert _timeline(directory) == []
    assert _frames(directory) == ["notes.txt"]
    assert _add(store, b"three") == "000001"
    assert _frames(directory) == ["000001.jpg", "notes.txt"]


def test_resume_at_the_cap_evicts_the_oldest_plain_frame_and_never_reuses_a_missing_frame_id(tmp_path):
    directory = tmp_path / "job"
    store = _store(telemetry.ReplayTarget(directory), cap=6)
    _add(store, b"aa")
    _add(store, b"bb", key_moment=True)
    _add(store, b"cc")
    store.close()

    store = _store(telemetry.ReplayTarget(directory), cap=6, resume=True)
    assert _add(store, b"dd") == "000004"
    assert _frames(directory) == ["000002.jpg", "000003.jpg", "000004.jpg"]
    store.close()

    (directory / "browser" / "frames" / "000004.jpg").unlink()
    store = _store(telemetry.ReplayTarget(directory), cap=6, resume=True)
    assert _add(store, b"ee") == "000005"
    assert _add(store, b"ff") == "000006"
    assert _frames(directory) == ["000002.jpg", "000005.jpg", "000006.jpg"]
    assert [record["frame_id"] for record in _timeline(directory)] == [f"{seq:06d}" for seq in range(1, 7)]


def test_unwritable_target_turns_store_off_with_one_line(tmp_path):
    (tmp_path / "job").write_text("not a directory")
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(tmp_path / "job"), log)
    assert len(log) == 1 and log[0].startswith("browser: frame store off (")
    assert _add(store, b"one") is None
    assert len(log) == 1


def test_frames_dir_gone_mid_run_turns_store_off_once(tmp_path):
    directory = tmp_path / "job"
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(directory), log)
    assert _add(store, b"one") == "000001"
    shutil.rmtree(directory / "browser" / "frames")
    assert _add(store, b"two") is None
    assert len(log) == 1 and log[0].startswith("browser: frame store off (")
    assert _add(store, b"three") is None
    assert len(log) == 1


def _failing_frame_write(monkeypatch, failing: bytes, stage: str) -> None:
    import lib.browser_stream as browser_stream
    write_all, publish = browser_stream._write_all, browser_stream._publish_fd
    pending: list[int] = []

    def write(fd: int, data: bytes) -> None:
        if data != failing:
            return write_all(fd, data)
        if stage == "write":
            os.write(fd, data[:5])
            raise OSError(28, "No space left on device")
        write_all(fd, data)
        pending.append(fd)

    def publish_fd(fd: int, gid: int, truncate: bool = False) -> None:
        if fd in pending:
            raise OSError(1, "Operation not permitted")
        publish(fd, gid, truncate=truncate)

    monkeypatch.setattr(browser_stream, "_write_all", write)
    monkeypatch.setattr(browser_stream, "_publish_fd", publish_fd)


@pytest.mark.parametrize("stage", ["write", "publish"])
def test_failed_frame_write_leaves_frames_under_cap(tmp_path, monkeypatch, stage):
    directory = tmp_path / "job"
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(directory), log, cap=10)
    assert _add(store, b"a" * 8) == "000001"
    _failing_frame_write(monkeypatch, b"b" * 8, stage)
    assert _add(store, b"b" * 8) is None
    assert store.available is False
    assert len(log) == 1 and log[0].startswith("browser: frame store off (")
    frames = directory / "browser" / "frames"
    assert sum(path.stat().st_size for path in frames.iterdir()) <= 10
    assert "000002.jpg" not in _frames(directory)


def test_refused_target_logs_once(tmp_path):
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(tmp_path / "job", "/srv/replay", "replay root is $HOME or above it"), log)
    assert log == ["browser: frame store off (replay root is $HOME or above it)"]
    assert _add(store, b"one") is None
    assert not (tmp_path / "job").exists()


@pytest.fixture
def replay_base():
    base = Path(tempfile.mkdtemp(prefix="replay-", dir="/tmp")).resolve()
    base.chmod(0o755)
    yield base
    shutil.rmtree(base)


def _shared_root(base: Path) -> Path:
    root = base / "replay"
    root.mkdir()
    root.chmod(0o755)
    (root / BOT).mkdir()
    (root / BOT).chmod(0o750)
    return root


def test_shared_root_publishes_group_readable(replay_base):
    root = _shared_root(replay_base)
    directory = root / BOT / JOB
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(directory, str(root)), log)
    assert _add(store, b"one") == "000001"
    store.close()
    assert log == []
    gid = (root / BOT).stat().st_gid
    for path in (directory / "browser", directory / "browser" / "frames"):
        assert _mode(path) & ~stat.S_ISGID == 0o750
        assert path.stat().st_gid == gid
    for path in (directory / "browser" / "timeline.jsonl", directory / "browser" / "frames" / "000001.jpg"):
        assert _mode(path) == 0o640
        assert path.stat().st_gid == gid


def _other_group(path: Path) -> int:
    for gid in os.getgroups():
        if gid == path.stat().st_gid:
            continue
        try:
            os.chown(path, -1, gid)
        except OSError:
            continue
        return gid
    pytest.skip("needs a second usable group")


def test_shared_root_files_take_the_bot_dirs_group(replay_base):
    root = _shared_root(replay_base)
    gid = _other_group(root / BOT)
    (root / BOT).chmod(0o2750)
    directory = root / BOT / JOB
    store = _store(telemetry.ReplayTarget(directory, str(root)))
    assert _add(store, b"one") == "000001"
    store.close()
    for path in (directory / "browser", directory / "browser" / "frames",
                 directory / "browser" / "timeline.jsonl", directory / "browser" / "frames" / "000001.jpg"):
        assert path.stat().st_gid == gid


def test_shared_root_refuses_a_loose_browser_dir(replay_base):
    root = _shared_root(replay_base)
    directory = root / BOT / JOB
    (directory / "browser").mkdir(parents=True)
    directory.chmod(0o750)
    (directory / "browser").chmod(0o777)
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(directory, str(root)), log)
    assert len(log) == 1 and "browser: frame store off" in log[0]
    assert _add(store, b"one") is None


def test_shared_root_makes_new_browser_dirs_0750_under_umask_077(replay_base, tmp_path):
    root = _shared_root(replay_base)
    (root / BOT).chmod(0o2750)
    directory = root / BOT / JOB
    directory.mkdir()
    directory.chmod(0o2750)
    log: list[str] = []
    old_umask = os.umask(0o077)
    try:
        events = telemetry.EventLog(directory / "stream.jsonl", log=log.append, records=True, shared_root=str(root))
        store = _store(telemetry.ReplayTarget(directory, str(root)), log)
    finally:
        os.umask(old_umask)
    assert events.available and store.available, log
    assert _add(store, b"one") == "000001"
    store.close()
    events.close()
    assert log == []
    gid = (root / BOT).stat().st_gid
    for path in (directory / "browser", directory / "browser" / "frames"):
        assert _mode(path) == 0o2750
        assert path.stat().st_gid == gid


def test_shared_root_new_browser_dirs_take_the_bot_dirs_group_without_setgid(replay_base):
    root = _shared_root(replay_base)
    gid = _other_group(root / BOT)
    directory = root / BOT / JOB
    directory.mkdir()
    directory.chmod(0o750)
    os.chown(directory, -1, gid)
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(directory, str(root)), log)
    assert store.available, log
    for path in (directory / "browser", directory / "browser" / "frames"):
        assert path.stat().st_gid == gid
        assert _mode(path) & ~stat.S_ISGID == 0o750


@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_shared_root_nonmember_bot_keeps_group_inheritance(replay_base, monkeypatch, umask):
    root = _shared_root(replay_base)
    (root / BOT).chmod(0o2750)
    directory = root / BOT / JOB
    directory.mkdir()
    directory.chmod(0o2750)
    real_fchmod = os.fchmod
    chowned: list[int] = []

    def nonmember_fchown(fd: int, uid: int, gid: int) -> None:
        chowned.append(fd)
        raise PermissionError(1, "Operation not permitted")

    def nonmember_fchmod(fd: int, mode: int) -> None:
        real_fchmod(fd, mode & ~stat.S_ISGID if stat.S_ISDIR(os.fstat(fd).st_mode) else mode)

    monkeypatch.setattr(os, "fchown", nonmember_fchown)
    monkeypatch.setattr(os, "fchmod", nonmember_fchmod)
    log: list[str] = []
    old_umask = os.umask(umask)
    try:
        events = telemetry.EventLog(directory / "stream.jsonl", log=log.append, records=True, shared_root=str(root))
        store = _store(telemetry.ReplayTarget(directory, str(root)), log)
    finally:
        os.umask(old_umask)
    assert events.available and store.available, log
    assert _add(store, b"one") == "000001"
    store.close()
    events.close()
    assert log == [] and chowned == []
    gid = (root / BOT).stat().st_gid
    for path in (directory, directory / "browser", directory / "browser" / "frames"):
        assert _mode(path) == 0o2750, path
        assert path.stat().st_gid == gid
    for path in (directory / "browser" / "timeline.jsonl", directory / "browser" / "frames" / "000001.jpg"):
        assert _mode(path) == 0o640
        assert path.stat().st_gid == gid


@pytest.mark.parametrize("field", ["url", "title", "action"])
def test_lone_surrogate_in_a_record_field_is_replaced(tmp_path, field):
    directory = tmp_path / "job"
    log: list[str] = []
    store = _store(telemetry.ReplayTarget(directory), log)
    fields = {"url": "https://host.example/", "title": "page", "action": "click"}
    fields[field] += json.loads(r'"\ud83d"')
    assert store.add(b"jpeg", 1.0, fields["url"], fields["title"], fields["action"], False) == "000001"
    store.close()
    assert store.available and log == []
    [record] = _timeline(directory)
    assert record["frame_id"] == "000001"
    assert record[field].endswith("?")
    assert _frames(directory) == ["000001.jpg"]


TARGET = "TARGET-1"
ENDPOINT = f"ws://127.0.0.1:9222/devtools/page/{TARGET}"


class FakeCdp:
    def __init__(self, script: list[tuple[float, dict | None]], now: list[float]) -> None:
        self.script = list(script)
        self.now = now
        self.sent: list[tuple[str, dict]] = []
        self.closed = False

    def call(self, method: str, params: dict[str, Any] | None = None) -> int:
        self.sent.append((method, params or {}))
        return len(self.sent)

    def recv(self, timeout: float) -> dict[str, Any] | None:
        if not self.script:
            raise ConnectionClosed("script done")
        self.now[0], message = self.script.pop(0)
        return message

    def close(self) -> None:
        self.closed = True


class Frames:
    def __init__(self) -> None:
        self.session_id = 0

    def __call__(self, data: bytes) -> dict:
        self.session_id += 1
        return {"method": "Page.screencastFrame",
                "params": {"data": base64.b64encode(data).decode(), "sessionId": self.session_id, "metadata": {}}}


def event(method: str, **params: Any) -> dict:
    return {"method": method, "params": params}


def target_info(target_id: str, url: str, title: str) -> dict:
    return event("Target.targetInfoChanged", targetInfo={"targetId": target_id, "url": url, "title": title, "type": "page"})


class Run(NamedTuple):
    cdp: FakeCdp
    calls: list[tuple[str, str, str, bool, str | None]]
    directory: Path


def _record(tmp_path: Path, script: list[tuple[float, dict | None]], on_frame=None) -> Run:
    now = [0.0]
    cdp = FakeCdp(script, now)
    directory = tmp_path / "job"
    calls: list[tuple[str, str, str, bool, str | None]] = []
    recorder = BrowserStreamRecorder(ENDPOINT, _store(telemetry.ReplayTarget(directory)),
                                     on_frame or (lambda *args: calls.append(args)), lambda: now[0],
                                     connect=lambda endpoint: cdp)
    recorder.start()
    recorder.run()
    return Run(cdp, calls, directory)


def _jpgs(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted((directory / "browser" / "frames").iterdir())}


def test_start_enables_domains_installs_the_click_listener_then_starts_a_jpeg_screencast(tmp_path):
    run = _record(tmp_path, [])
    assert run.cdp.sent[:8] == [
        ("Page.enable", {}), ("Runtime.enable", {}), ("Log.enable", {}),
        ("Target.setDiscoverTargets", {"discover": True}),
        ("Runtime.addBinding", {"name": CLICK_BINDING}),
        ("Page.addScriptToEvaluateOnNewDocument", {"source": CLICK_LISTENER}),
        ("Runtime.evaluate", {"expression": CLICK_LISTENER}),
        ("Page.startScreencast", {"format": "jpeg", "quality": 65}),
    ]
    assert run.cdp.sent[8:] == [("Page.stopScreencast", {})]
    assert run.cdp.closed


def test_click_listener_is_passive_capture_and_never_blocks_the_page():
    assert CLICK_BINDING in CLICK_LISTENER
    assert "capture: true" in CLICK_LISTENER and "passive: true" in CLICK_LISTENER
    assert "preventDefault" not in CLICK_LISTENER and "stopPropagation" not in CLICK_LISTENER


def test_every_frame_is_acked_with_its_session_id(tmp_path):
    frames = Frames()
    run = _record(tmp_path, [(0.1 * n, frames(b"jpeg %d" % n)) for n in range(5)])
    acks = [params for method, params in run.cdp.sent if method == "Page.screencastFrameAck"]
    assert acks == [{"sessionId": n} for n in range(1, 6)]


def test_throttle_writes_at_most_two_frames_a_second_latest_wins(tmp_path):
    frames = Frames()
    script = [(round(0.1 * n, 1), frames(b"jpeg %d" % n)) for n in range(8)] + [(1.0, None)]
    run = _record(tmp_path, script)
    records = _timeline(run.directory)
    assert [record["ts"] for record in records] == [0.0, 0.5, 1.0]
    assert list(_jpgs(run.directory).values()) == [b"jpeg 0", b"jpeg 5", b"jpeg 7"]
    assert all(later - earlier >= 0.5 for earlier, later in zip([r["ts"] for r in records], [r["ts"] for r in records][1:]))
    assert [(frame_id, action, key) for frame_id, _, action, key, _ in run.calls] == [
        ("000001", "frame", False), ("000002", "frame", False), ("000003", "frame", False)]


def test_idle_page_writes_one_file_for_ten_identical_frames(tmp_path):
    frames = Frames()
    run = _record(tmp_path, [(0.6 * n, frames(b"idle")) for n in range(10)])
    assert list(_jpgs(run.directory)) == ["000001.jpg"]
    assert [record["frame_id"] for record in _timeline(run.directory)] == ["000001"]
    assert len(run.calls) == 1


@pytest.mark.parametrize(("message", "action"), [
    (event("Page.frameNavigated", frame={"id": "main", "url": "https://host.example/next"}), "navigation"),
    (event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1), "click"),
    (event("Runtime.exceptionThrown", timestamp=1, exceptionDetails={"text": "boom"}), "error"),
    (event("Log.entryAdded", entry={"level": "error", "text": "boom", "source": "javascript"}), "error"),
])
def test_key_moments_mark_the_next_written_frame(tmp_path, message, action):
    frames = Frames()
    run = _record(tmp_path, [(0.0, frames(b"one")), (0.3, frames(b"two")), (0.4, message), (0.6, None)])
    records = _timeline(run.directory)
    assert [(record["action"], record["key_moment"]) for record in records] == [("frame", False), (action, True)]
    assert run.calls[-1][2:4] == (action, True)


@pytest.mark.parametrize("message", [
    event("Page.frameNavigated", frame={"id": "child", "parentId": "main", "url": "https://ads.example/"}),
    event("Runtime.bindingCalled", name="someoneElse", payload="", executionContextId=1),
    event("Log.entryAdded", entry={"level": "warning", "text": "meh", "source": "javascript"}),
    {"id": 3, "result": {}},
])
def test_non_key_events_do_not_mark(tmp_path, message):
    frames = Frames()
    run = _record(tmp_path, [(0.0, frames(b"one")), (0.3, frames(b"two")), (0.4, message), (0.6, None)])
    assert [(record["action"], record["key_moment"]) for record in _timeline(run.directory)] == [
        ("frame", False), ("frame", False)]


def test_key_moment_on_an_idle_page_lands_on_the_last_frame(tmp_path):
    frames = Frames()
    click = event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)
    run = _record(tmp_path, [(0.0, frames(b"idle")), (5.0, click)])
    assert [(record["frame_id"], record["action"], record["key_moment"]) for record in _timeline(run.directory)] == [
        ("000001", "frame", False), ("000001", "click", True)]
    assert list(_jpgs(run.directory)) == ["000001.jpg"]
    assert run.calls == [("000001", "", "frame", False, None), ("000001", "", "click", True, None)]


def test_url_and_title_come_from_the_watched_target_only(tmp_path):
    frames = Frames()
    run = _record(tmp_path, [
        (0.0, target_info(TARGET, "https://host.example/a", "Page A")),
        (0.1, target_info("OTHER", "https://other.example/", "Other")),
        (0.2, frames(b"one")),
    ])
    [record] = _timeline(run.directory)
    assert (record["url"], record["title"]) == ("https://host.example/a", "Page A")
    assert run.calls == [("000001", "https://host.example/a", "frame", False, None)]


def test_every_sent_method_is_allowlisted_and_none_is_input(tmp_path):
    frames = Frames()
    script = [(0.0, frames(b"one")), (0.1, target_info(TARGET, "https://host.example/", "t")),
              (0.6, event("Page.frameNavigated", frame={"id": "main"})), (0.7, frames(b"two")), (1.2, None)]
    run = _record(tmp_path, script)
    methods = {method for method, _ in run.cdp.sent}
    assert methods <= ALLOWED_METHODS
    assert not any(method.startswith("Input.") for method in methods | ALLOWED_METHODS)


def test_send_refuses_a_method_outside_the_allowlist(tmp_path):
    cdp = FakeCdp([], [0.0])
    recorder = BrowserStreamRecorder(ENDPOINT, _store(telemetry.ReplayTarget(tmp_path / "job")), lambda *a: None,
                                     connect=lambda endpoint: cdp)
    recorder.start()
    with pytest.raises(ValueError):
        recorder._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 1, "y": 1})
    assert "Input.dispatchMouseEvent" not in [method for method, _ in cdp.sent]


class IdleCdp(FakeCdp):
    def recv(self, timeout: float) -> dict[str, Any] | None:
        threading.Event().wait(min(timeout, 0.05))
        return None


def test_stop_from_another_thread_ends_run(tmp_path):
    cdp = IdleCdp([], [0.0])
    recorder = BrowserStreamRecorder(ENDPOINT, _store(telemetry.ReplayTarget(tmp_path / "job")), lambda *a: None,
                                     connect=lambda endpoint: cdp)
    recorder.start()
    thread = threading.Thread(target=recorder.run, daemon=True)
    thread.start()
    recorder.stop()
    thread.join(2)
    assert not thread.is_alive()
    assert cdp.sent[-1] == ("Page.stopScreencast", {}) and cdp.closed


def test_on_frame_feeds_session_replay_stream(tmp_path):
    import sqlite3

    db = tmp_path / "orch.db"
    messages: list[str] = []
    ticks = iter(range(2000, 100000))
    session = telemetry.Session(
        connect=lambda: sqlite3.connect(db), job_id=JOB, bot=BOT, repo="acme/widgets", harness="claude",
        flags=telemetry.stream_flags(["claude"]),
        raw_log=telemetry.EventLog(tmp_path / "state" / "events.jsonl", log=messages.append),
        scrub=telemetry.Scrubber({}), log=messages.append, stdout=io.BytesIO(),
        clock=lambda: float(next(ticks)), text=True,
    )
    frames = Frames()
    click = event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)
    run = _record(tmp_path, [
        (0.0, target_info(TARGET, "https://host.example/", "Home")),
        (0.1, frames(b"one")), (0.4, frames(b"two")), (0.5, click), (0.7, None), (9.0, click),
    ], on_frame=session.record_browser_frame)
    session.finish(0)
    events = [json.loads(line) for line in (tmp_path / "state" / "stream.jsonl").read_text().splitlines()]
    browser = [{key: item[key] for key in ("frame_id", "url", "action", "key_moment")}
               for item in events if item["kind"] == "browser"]
    timeline = [{key: record[key] for key in ("frame_id", "url", "action", "key_moment")}
                for record in _timeline(run.directory)]
    assert browser == timeline == [
        {"frame_id": "000001", "url": "https://host.example/", "action": "frame", "key_moment": False},
        {"frame_id": "000002", "url": "https://host.example/", "action": "click", "key_moment": True},
        {"frame_id": "000002", "url": "https://host.example/", "action": "click", "key_moment": True},
    ]
    assert messages == []


def test_a_malformed_frame_ends_the_recorder_quietly(tmp_path):
    run = _record(tmp_path, [(0.0, event("Page.screencastFrame", data="not base64!", sessionId=1)), (0.6, None)])
    assert run.cdp.sent[-1] == ("Page.stopScreencast", {}) and run.cdp.closed
    assert _jpgs(run.directory) == {}


def test_an_unpublished_duplicate_does_not_delay_the_next_change(tmp_path):
    frames = Frames()
    run = _record(tmp_path, [(0.0, frames(b"A")), (0.5, frames(b"A")), (0.51, frames(b"B")), (1.0, None)])
    assert [(record["frame_id"], record["ts"]) for record in _timeline(run.directory)] == [
        ("000001", 0.0), ("000002", 0.51)]
    assert list(_jpgs(run.directory).values()) == [b"A", b"B"]


def test_a_key_moment_on_the_shown_frame_does_not_delay_the_next_change(tmp_path):
    frames = Frames()
    click = event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)
    run = _record(tmp_path, [(0.0, frames(b"A")), (0.6, click), (0.7, frames(b"B")), (1.0, None)])
    assert [(record["frame_id"], record["ts"], record["action"]) for record in _timeline(run.directory)] == [
        ("000001", 0.0, "frame"), ("000001", 0.6, "click"), ("000002", 0.7, "frame")]


def _session(tmp_path: Path, messages: list[str]) -> telemetry.Session:
    import sqlite3

    ticks = iter(range(2000, 100000))
    return telemetry.Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), job_id=JOB, bot=BOT, repo="acme/widgets",
        harness="claude", flags=telemetry.stream_flags(["claude"]),
        raw_log=telemetry.EventLog(tmp_path / "state" / "events.jsonl", log=messages.append),
        scrub=telemetry.Scrubber({}), log=messages.append, stdout=io.BytesIO(),
        clock=lambda: float(next(ticks)), text=True,
    )


def _streamed(tmp_path: Path, run: Run, session: telemetry.Session) -> tuple[list[tuple], list[tuple]]:
    session.finish(0)
    fields = ("frame_id", "url", "action", "key_moment")
    events = [json.loads(line) for line in (tmp_path / "state" / "stream.jsonl").read_text().splitlines()]
    browser = [tuple(item[key] for key in fields) for item in events if item["kind"] == "browser"]
    return browser, [tuple(record[key] for key in fields) for record in _timeline(run.directory)]


def test_every_key_moment_in_one_throttle_interval_is_recorded(tmp_path):
    messages: list[str] = []
    session = _session(tmp_path, messages)
    frames = Frames()
    home, nxt = "https://host.example/home", "https://host.example/next"
    run = _record(tmp_path, [
        (0.0, target_info(TARGET, home, "Home")), (0.0, frames(b"home")),
        (0.1, event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)),
        (0.15, event("Page.frameNavigated", frame={"id": "main", "url": nxt})),
        (0.16, target_info(TARGET, nxt, "Next")),
        (0.2, event("Runtime.exceptionThrown", timestamp=1, exceptionDetails={"text": "boom"})),
        (0.3, frames(b"next")), (0.5, None),
    ], on_frame=session.record_browser_frame)
    browser, timeline = _streamed(tmp_path, run, session)
    assert browser == timeline == [
        ("000001", home, "frame", False), ("000001", home, "click", True),
        ("000001", home, "navigation", True), ("000001", home, "error", True),
        ("000002", nxt, "frame", False),
    ]
    assert list(_jpgs(run.directory)) == ["000001.jpg", "000002.jpg"]
    assert messages == []


def test_key_moments_queued_on_a_pending_frame_are_all_recorded_once_it_is_written(tmp_path):
    frames = Frames()
    run = _record(tmp_path, [
        (0.0, frames(b"one")), (0.2, frames(b"two")),
        (0.3, event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)),
        (0.4, event("Log.entryAdded", entry={"level": "error", "text": "boom", "source": "javascript"})),
        (0.6, None),
    ])
    assert [(record["frame_id"], record["action"], record["key_moment"]) for record in _timeline(run.directory)] == [
        ("000001", "frame", False), ("000002", "click", True), ("000002", "error", True)]
    assert list(_jpgs(run.directory).values()) == [b"one", b"two"]


def test_key_moments_before_the_first_frame_land_on_it(tmp_path):
    frames = Frames()
    run = _record(tmp_path, [
        (0.0, event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)),
        (0.1, event("Page.frameNavigated", frame={"id": "main"})), (0.2, frames(b"one")),
    ])
    assert [(record["frame_id"], record["action"]) for record in _timeline(run.directory)] == [
        ("000001", "click"), ("000001", "navigation")]


def test_a_pending_frame_keeps_the_page_it_was_captured_on(tmp_path):
    messages: list[str] = []
    session = _session(tmp_path, messages)
    frames = Frames()
    home, nxt = "https://host.example/home", "https://host.example/next"
    run = _record(tmp_path, [
        (0.0, target_info(TARGET, home, "Home")), (0.0, frames(b"home 1")), (0.1, frames(b"home 2")),
        (0.2, target_info(TARGET, nxt, "Next")), (0.5, None),
    ], on_frame=session.record_browser_frame)
    browser, timeline = _streamed(tmp_path, run, session)
    assert browser == timeline == [("000001", home, "frame", False), ("000002", home, "frame", False)]
    assert [record["title"] for record in _timeline(run.directory)] == ["Home", "Home"]


def test_a_key_moment_on_a_shown_frame_keeps_that_frames_page(tmp_path):
    frames = Frames()
    home, nxt = "https://host.example/home", "https://host.example/next"
    run = _record(tmp_path, [
        (0.0, target_info(TARGET, home, "Home")), (0.0, frames(b"home")),
        (1.0, target_info(TARGET, nxt, "Next")),
        (1.1, event("Runtime.exceptionThrown", timestamp=1, exceptionDetails={"text": "boom"})),
    ])
    assert [(record["url"], record["title"], record["action"]) for record in _timeline(run.directory)] == [
        (home, "Home", "frame"), (home, "Home", "error")]
    assert run.calls[-1] == ("000001", home, "error", True, "boom")


@pytest.mark.parametrize("before", [[], [(0.05, b"home changed")]])
def test_a_key_moment_on_a_pending_duplicate_of_the_shown_frame_reuses_it_before_the_page_changes(tmp_path, before):
    messages: list[str] = []
    session = _session(tmp_path, messages)
    frames = Frames()
    home, nxt = "https://host.example/home", "https://host.example/next"
    run = _record(tmp_path, [
        (0.0, target_info(TARGET, home, "Home")), (0.0, frames(b"A")),
        *[(ts, frames(data)) for ts, data in before], (0.1, frames(b"A")),
        (0.2, event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)),
        (0.25, target_info(TARGET, nxt, "Next")), (0.3, frames(b"B")), (0.5, None),
    ], on_frame=session.record_browser_frame)
    browser, timeline = _streamed(tmp_path, run, session)
    assert browser == timeline == [
        ("000001", home, "frame", False), ("000001", home, "click", True), ("000002", nxt, "frame", False)]
    assert [record["ts"] for record in _timeline(run.directory)] == [0.0, 0.2, 0.5]
    assert list(_jpgs(run.directory).values()) == [b"A", b"B"]
    assert messages == []


GH_TOKEN = "gh" + "p_" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"


def _details(tmp_path: Path, directory: Path) -> tuple[list[str | None], list[str | None]]:
    events = [json.loads(line) for line in (tmp_path / "state" / "stream.jsonl").read_text().splitlines()]
    streamed = [item.get("detail") for item in events if item["kind"] == "browser"]
    return streamed, [record.get("detail") for record in _timeline(directory)]


def _error_run(tmp_path: Path, message: dict, session: telemetry.Session) -> tuple[list, list]:
    frames = Frames()
    run = _record(tmp_path, [(0.0, frames(b"one")), (0.3, frames(b"two")), (0.4, message), (0.6, None)],
                  on_frame=session.record_browser_frame)
    session.finish(0)
    return _details(tmp_path, run.directory)


@pytest.mark.parametrize(("details", "detail"), [
    ({"text": "Uncaught", "exception": {"description": "TypeError: x is undefined\n    at main.js:1:2"}},
     "TypeError: x is undefined"),
    ({"text": "Uncaught", "exception": {"value": "\nthrown string\nsecond"}}, "thrown string"),
    ({"text": "Uncaught boom", "exception": {"description": "  ", "value": 7}}, "Uncaught boom"),
    ({"text": "", "exception": {}}, None),
    ("not a dict", None),
])
def test_runtime_exception_thrown_records_its_message_as_detail(tmp_path, details, detail):
    session = _session(tmp_path, [])
    message = event("Runtime.exceptionThrown", timestamp=1, exceptionDetails=details)
    assert _error_run(tmp_path, message, session) == ([None, detail], [None, detail])


def test_log_entry_added_error_records_its_text_as_detail(tmp_path):
    session = _session(tmp_path, [])
    message = event("Log.entryAdded", entry={"level": "error", "text": "Failed to load resource", "source": "network"})
    detail = "Failed to load resource"
    assert _error_run(tmp_path, message, session) == ([None, detail], [None, detail])


def test_frames_without_detail_omit_the_key(tmp_path):
    session = _session(tmp_path, [])
    click = event("Runtime.bindingCalled", name=CLICK_BINDING, payload="", executionContextId=1)
    _error_run(tmp_path, click, session)
    events = [json.loads(line) for line in (tmp_path / "state" / "stream.jsonl").read_text().splitlines()]
    assert all("detail" not in item for item in events if item["kind"] == "browser")
    assert all("detail" not in record for record in _timeline(tmp_path / "job"))


def _secret_session(tmp_path: Path, scrubber: telemetry.Scrubber) -> telemetry.Session:
    import sqlite3

    ticks = iter(range(2000, 100000))
    return telemetry.Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), job_id=JOB, bot=BOT, repo="acme/widgets",
        harness="claude", flags=telemetry.stream_flags(["claude"]),
        raw_log=telemetry.EventLog(tmp_path / "state" / "events.jsonl", log=lambda line: None),
        scrub=scrubber, log=lambda line: None, stdout=io.BytesIO(), clock=lambda: float(next(ticks)), text=True,
    )


def test_error_detail_scrubs_secrets_tokens_url_queries_and_host_paths(tmp_path):
    session = _secret_session(tmp_path, telemetry.Scrubber({"API_TOKEN": SECRET}))
    text = (f"leaked {SECRET} with Bearer {GH_TOKEN} from https://api.example/v1?key=queryvalue#frag "
            "then read /Users/someone/repo/app.js")
    streamed, timeline = _error_run(tmp_path, event("Log.entryAdded", entry={"level": "error", "text": text}),
                                    session)
    assert streamed == timeline
    detail = timeline[1]
    assert detail == "leaked [redacted-env] with Bearer [redacted] from [redacted-url] then read [path]"
    for leak in (SECRET, GH_TOKEN, "queryvalue", "frag", "/Users/"):
        assert leak not in (tmp_path / "state" / "stream.jsonl").read_text()
        assert leak not in (tmp_path / "job" / "browser" / "timeline.jsonl").read_text()


def test_secrets_are_matched_on_the_raw_text_and_url_queries_are_stripped():
    seen: list[str] = []

    class Spy(telemetry.Scrubber):
        def __call__(self, value: object, limit: int = telemetry.LABEL_LIMIT) -> str:
            seen.append(str(value))
            return str(value)

    raw = "GET https://h.example/a?b=c#d and\x07 http://x.example?t=1  failed"
    telemetry.scrub_browser_detail(Spy({}), raw)
    assert seen == [raw, "GET https://h.example/a and http://x.example  failed"]


def test_a_blind_scrubber_suppresses_detail_but_keeps_the_error_key_moment(tmp_path):
    session = _secret_session(tmp_path, telemetry.Scrubber({}, blind=True))
    frames = Frames()
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), telemetry.Scrubber({}, blind=True), lambda line: None)
    cdp = FakeCdp([(0.0, frames(b"one")), (0.3, frames(b"two")),
                   (0.4, event("Runtime.exceptionThrown", exceptionDetails={"text": f"boom {SECRET}"})),
                   (0.6, None)], [0.0])
    recorder = BrowserStreamRecorder(ENDPOINT, store, session.record_browser_frame, lambda: cdp.now[0],
                                     connect=lambda endpoint: cdp)
    recorder.start()
    recorder.run()
    session.finish(0)
    records = _timeline(tmp_path / "job")
    assert [(record["action"], record["key_moment"]) for record in records] == [("frame", False), ("error", True)]
    assert _details(tmp_path, tmp_path / "job") == ([None, None], [None, None])
    assert all("detail" not in record for record in records)


def test_detail_is_one_line_clipped_to_240_after_scrubbing():
    scrub = telemetry.Scrubber({"API_TOKEN": SECRET})
    detail = telemetry.scrub_browser_detail(scrub, "a\x00b\x07c\r\n\td " + "x" * 300)
    assert detail is not None and detail.startswith("abc d x") and len(detail) == telemetry.BROWSER_DETAIL_LIMIT
    assert detail.endswith("…") and "\n" not in detail
    straddling = telemetry.scrub_browser_detail(scrub, "y" * 230 + " " + SECRET + " /home/user/repo/app.js")
    assert straddling is not None and len(straddling) <= telemetry.BROWSER_DETAIL_LIMIT
    assert SECRET[:4] not in straddling and "/home" not in straddling
    assert telemetry.scrub_browser_detail(scrub, "\x00 \n\t") is None
    assert telemetry.scrub_browser_detail(scrub, None) is None


@pytest.mark.parametrize(("meta", "detail"), [
    ({"action": "error", "key_moment": True, "detail": "Uncaught ReferenceError: y"}, "Uncaught ReferenceError: y"),
    ({"action": "error", "key_moment": True, "error": f"console error {SECRET}"}, "console error [redacted-env]"),
    ({"action": "error", "key_moment": True, "detail": " ", "error": "fallback"}, "fallback"),
    ({"action": "error", "key_moment": True, "detail": 3}, None),
    ({"action": "frame"}, None),
])
def test_browser_capture_sidecar_detail_reaches_timeline_and_stream(tmp_path, meta, detail):
    capture = tmp_path / "capture"
    capture.mkdir()
    (capture / "1.jpg").write_bytes(b"\xff\xd8frame")
    (capture / "1.json").write_text(json.dumps(meta))
    session = _secret_session(tmp_path, telemetry.Scrubber({"API_TOKEN": SECRET}))
    store = _store(telemetry.ReplayTarget(tmp_path / "job"))
    _BrowserCapture(capture, store, lambda key, text: None).ingest(session.record_browser_frame, float("inf"), session.record_scenario)
    session.finish(0)
    assert _details(tmp_path, tmp_path / "job") == ([detail], [detail])


FIXTURE_SECRETS = ["review dummy passphrase", "review  dummy  passphrase", "review\tdummy\npassphrase",
                   "review dummy\x07 passphrase", "review?dummy#passphrase"]


@pytest.mark.parametrize("secret", FIXTURE_SECRETS)
def test_secret_matching_runs_before_lossy_normalization(secret):
    scrub = telemetry.Scrubber({"PASSWORD": secret})
    assert scrub("Example error: " + secret) == "Example error: [redacted-env]"
    assert telemetry.scrub_browser_detail(scrub, "Example error: " + secret) == "Example error: [redacted-env]"


@pytest.mark.parametrize("secret", FIXTURE_SECRETS)
def test_sidecar_detail_with_a_whitespace_secret_is_redacted(tmp_path, secret):
    scrub = telemetry.Scrubber({"PASSWORD": secret})
    capture = tmp_path / "capture"
    capture.mkdir()
    (capture / "1.jpg").write_bytes(b"\xff\xd8frame")
    (capture / "1.json").write_text(json.dumps({"action": "error", "key_moment": True,
                                                "detail": "Example error: " + secret}))
    session = _secret_session(tmp_path, scrub)
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), scrub, lambda line: None)
    calls: list[tuple] = []
    _BrowserCapture(capture, store, lambda key, text: None).ingest(
        lambda *args: (calls.append(args), session.record_browser_frame(*args)), float("inf"), session.record_scenario)
    session.finish(0)
    expected = "Example error: [redacted-env]"
    assert [call[-1] for call in calls] == [expected]
    assert _details(tmp_path, tmp_path / "job") == ([expected], [expected])


@pytest.mark.parametrize("secret", FIXTURE_SECRETS)
@pytest.mark.parametrize("handler", ["exception", "log"])
def test_cdp_error_detail_with_a_whitespace_secret_is_redacted(tmp_path, secret, handler):
    scrub = telemetry.Scrubber({"PASSWORD": secret})
    text = "Example error: " + secret
    message = (event("Runtime.exceptionThrown", exceptionDetails={"text": text}) if handler == "exception"
               else event("Log.entryAdded", entry={"level": "error", "text": text}))
    session = _secret_session(tmp_path, scrub)
    frames = Frames()
    cdp = FakeCdp([(0.0, frames(b"one")), (0.3, frames(b"two")), (0.4, message), (0.6, None)], [0.0])
    calls: list[tuple] = []
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), scrub, lambda line: None)
    recorder = BrowserStreamRecorder(
        ENDPOINT, store, lambda *args: (calls.append(args), session.record_browser_frame(*args)),
        lambda: cdp.now[0], connect=lambda endpoint: cdp)
    recorder.start()
    recorder.run()
    session.finish(0)
    expected = "Example error: [redacted-env]"
    assert [call[-1] for call in calls] == [None, expected]
    assert _details(tmp_path, tmp_path / "job") == ([None, expected], [None, expected])
