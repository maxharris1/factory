from __future__ import annotations

import errno
import gzip
import http.client
import http.server
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import github_actions
from lib.github_actions import rate_limited
from lib.github_app_token import Stored, token_path, write_token
from lib.github_http import ApiRead, GitHubHttp, Tokens, _Deadline, parse_api_read
from lib.poll_source import _included_response, _status_code

JSON = "application/json; charset=utf-8"
SENTINEL = "SENTINEL-TOKEN-0123456789"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


@dataclass
class Reply:
    status: int = 200
    body: str | bytes = "{}"
    headers: tuple[tuple[str, str], ...] = (("Content-Type", JSON),)
    close: bool = False
    trickle: bool = False
    drip: bool = False
    arrived: threading.Event | None = None
    hold: threading.Event | None = None


@dataclass
class Server:
    port: int = 0
    connections: int = 0
    requests: list[tuple[str, list[tuple[str, str]]]] = field(default_factory=list)
    bodies: list[tuple[str, bytes]] = field(default_factory=list)
    scripts: dict[str, list[Reply]] = field(default_factory=dict)

    def script(self, path: str, *replies: Reply) -> None:
        self.scripts[path] = list(replies)

    def next_reply(self, path: str) -> Reply:
        replies = self.scripts.get(path, [Reply()])
        return replies.pop(0) if len(replies) > 1 else replies[0]

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]

    def header(self, index: int, name: str) -> list[str]:
        return [v for n, v in self.requests[index][1] if n.lower() == name.lower()]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _HTTPServer

    def setup(self) -> None:
        super().setup()
        self.server.state.connections += 1

    def do_GET(self) -> None:
        self._reply(b"")

    def do_POST(self) -> None:
        self._reply(self.rfile.read(int(self.headers.get("Content-Length", "0"))))

    def _reply(self, sent: bytes) -> None:
        state = self.server.state
        state.requests.append((self.path, list(self.headers.items())))
        state.bodies.append((self.command, sent))
        reply = state.next_reply(self.path)
        if reply.arrived is not None:
            reply.arrived.set()
        if reply.hold is not None:
            assert reply.hold.wait(5), "the held reply was never released"
        body = reply.body.encode() if isinstance(reply.body, str) else reply.body
        self.send_response_only(reply.status)
        for name, value in reply.headers:
            self.send_header(name, value)
        if reply.drip:
            self.send_header("Connection", "close")
        elif reply.status != 304:
            self.send_header("Content-Length", str(len(body) * (50 if reply.trickle else 1)))
        self.end_headers()
        pieces = [body[i : i + 1] for i in range(len(body))] if reply.drip else [body] * (50 if reply.trickle else 1)
        pause = 0.05 if reply.trickle else 0.02 if reply.drip else 0
        try:
            for piece in pieces:
                self.wfile.write(piece)
                self.wfile.flush()
                time.sleep(pause)
        except OSError:
            self.close_connection = True
        if reply.close:
            self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:
        pass


class _HTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    state: Server


@dataclass
class FakeGh:
    tokens: list[str] = field(default_factory=lambda: ["login-1"])
    returncode: int = 0
    calls: int = 0
    delay: float = 0.0
    gate: threading.Event | None = None
    timeouts: list[float] = field(default_factory=list)

    def __call__(self, argv: list[str], *, timeout: float, **_: object) -> subprocess.CompletedProcess[str]:
        assert argv[-4:] == ["auth", "token", "--hostname", "github.com"]
        self.timeouts.append(timeout)
        time.sleep(self.delay)
        if self.gate is not None:
            self.gate.wait(5)
        token = self.tokens[min(self.calls, len(self.tokens) - 1)]
        self.calls += 1
        return subprocess.CompletedProcess(argv, self.returncode, f"{token}\n", "")


@pytest.fixture
def server() -> Iterator[Server]:
    httpd = _HTTPServer(("127.0.0.1", 0), Handler)
    httpd.state = Server(port=httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield httpd.state
    httpd.shutdown()
    httpd.server_close()


def app_dir(tmp_path: Path, owner: str = "acme", token: str = "app-token") -> Path:
    stored = Stored(token, NOW - timedelta(minutes=5), NOW + timedelta(minutes=55))
    write_token(token_path(tmp_path, owner), stored, gid=None)
    return tmp_path


def local(port: int):
    return lambda timeout: http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)


def client(
    port: int,
    gh: FakeGh | None = None,
    directory: Path | None = None,
    environ: dict[str, str] | None = None,
    clock=time.monotonic,
    connect=None,
) -> GitHubHttp:
    tokens = Tokens(("gh",), directory, run=gh or FakeGh(), now=lambda: NOW)
    return GitHubHttp(tokens, environ or {}, connect=connect or local(port), clock=clock)


def unresolvable(timeout: float) -> http.client.HTTPConnection:
    raise socket.gaierror(8, "nodename nor servname provided, or not known")


class _Refused(http.client.HTTPConnection):
    def connect(self) -> None:
        raise ConnectionRefusedError(errno.ECONNREFUSED, os.strerror(errno.ECONNREFUSED))


def refused(timeout: float) -> http.client.HTTPConnection:
    return _Refused("127.0.0.1", 9, timeout=timeout)


def test_sequential_reads_share_one_connection_and_one_login_lookup(server: Server) -> None:
    gh = FakeGh()
    http_client = client(server.port, gh)

    results = [http_client.run(["api", f"repos/o/r/{n}"], None, 5) for n in range(5)]

    assert [r.returncode for r in results] == [0] * 5
    assert server.connections == 1
    assert gh.calls == 1
    assert server.header(0, "Authorization") == ["token login-1"]
    http_client.close()


def test_a_reused_connection_the_server_closed_is_retried_once_on_a_fresh_one(server: Server) -> None:
    server.script("/repos/o/r/first", Reply(close=True))
    server.script("/repos/o/r/second", Reply(body='{"ok":true}'))
    http_client = client(server.port)

    http_client.run(["api", "repos/o/r/first"], None, 5)
    second = http_client.run(["api", "repos/o/r/second"], None, 5)

    assert second.returncode == 0 and second.stdout == '{"ok":true}'
    assert server.connections == 2
    assert server.paths().count("/repos/o/r/second") == 1


def test_a_server_that_trickles_past_the_deadline_raises_timeout_expired(server: Server) -> None:
    server.script("/repos/o/r", Reply(body="x", trickle=True))
    http_client = client(server.port)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        http_client.run(["api", "repos/o/r"], None, 0.3)

    assert time.monotonic() - started < 0.6
    assert raised.value.cmd == ["gh", "api", "repos/o/r"]
    assert raised.value.timeout == 0.3


def test_a_close_delimited_body_dripping_past_the_deadline_raises_timeout_expired(server: Server) -> None:
    server.script("/repos/o/r", Reply(body="x" * 12, drip=True))
    http_client = client(server.port)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        http_client.run(["api", "repos/o/r"], None, 0.08)

    assert time.monotonic() - started < 0.2
    assert (raised.value.cmd, raised.value.timeout) == (["gh", "api", "repos/o/r"], 0.08)


def test_a_slow_login_lookup_spends_the_callers_deadline(server: Server) -> None:
    gate = threading.Event()
    gh = FakeGh(gate=gate)
    http_client = client(server.port, gh)

    with pytest.raises(subprocess.TimeoutExpired):
        # A shorter wait can end before a busy runner has started the lookup's thread.
        http_client.run(["api", "repos/o/r"], None, 1.0)

    assert gh.calls == 0
    assert gh.timeouts and gh.timeouts[0] <= 1.0
    gate.set()
    time.sleep(0.3)
    assert server.requests == []


def test_a_slow_name_lookup_spends_the_callers_deadline(server: Server) -> None:
    gate = threading.Event()
    connected = threading.Event()

    def slow(timeout: float) -> http.client.HTTPConnection:
        gate.wait(5)
        connected.set()
        return local(server.port)(timeout)

    http_client = client(server.port, connect=slow)

    with pytest.raises(subprocess.TimeoutExpired):
        http_client.run(["api", "repos/o/r"], None, 0.05)

    assert not connected.is_set()
    gate.set()
    time.sleep(0.3)
    assert server.requests == []


def test_if_none_match_goes_out_verbatim_and_a_304_prints_like_gh_include(server: Server) -> None:
    server.script(
        "/repos/o/r",
        Reply(304, "", (("ETag", 'W/"abc"'), ("x-ratelimit-remaining", "4999"))),
    )
    http_client = client(server.port)

    result = http_client.run(["api", "--include", "-H", 'If-None-Match: W/"abc"', "repos/o/r"], None, 5)

    assert server.header(0, "If-None-Match") == ['W/"abc"']
    assert result.returncode == 1
    assert result.stderr == "gh: HTTP 304\n"
    assert result.stdout == (
        'HTTP/1.1 304 Not Modified\nEtag: W/"abc"\r\nX-Ratelimit-Remaining: 4999\r\n\r\n'
    )
    status, headers, body = _included_response(result.stdout)
    assert (status, headers["etag"], body) == (304, 'W/"abc"', "")


def test_a_304_keeps_its_content_encoding_because_it_has_no_body(server: Server) -> None:
    server.script("/repos/o/r", Reply(304, "", (("ETag", 'W/"abc"'), ("Content-Encoding", "gzip"))))

    result = client(server.port).run(["api", "--include", "-H", 'If-None-Match: W/"abc"', "repos/o/r"], None, 5)

    assert result.stdout == 'HTTP/1.1 304 Not Modified\nContent-Encoding: gzip\r\nEtag: W/"abc"\r\n\r\n'
    assert (result.returncode, result.stderr) == (1, "gh: HTTP 304\n")


def test_an_empty_gzip_body_keeps_its_encoding_headers(server: Server) -> None:
    server.script("/repos/o/r", Reply(body=b"", headers=(("Content-Type", JSON), ("Content-Encoding", "gzip"))))

    result = client(server.port).run(["api", "-i", "repos/o/r"], None, 5)

    assert result.returncode == 0
    assert result.stdout == (
        f"HTTP/1.1 200 OK\nContent-Encoding: gzip\r\nContent-Length: 0\r\nContent-Type: {JSON}\r\n\r\n"
    )


def test_gzip_body_is_decoded_and_its_encoding_headers_dropped(server: Server) -> None:
    server.script(
        "/repos/o/r",
        Reply(body=gzip.compress(b'{"n":1}'), headers=(("Content-Type", JSON), ("Content-Encoding", "gzip"))),
    )
    http_client = client(server.port)

    result = http_client.run(["api", "-i", "repos/o/r"], None, 5)

    assert server.header(0, "Accept-Encoding") == ["gzip"]
    assert result.stdout == f"HTTP/1.1 200 OK\nContent-Type: {JSON}\r\n\r\n" + '{"n":1}'


def test_cache_replays_until_expiry_and_keys_on_if_none_match(server: Server) -> None:
    now = [100.0]
    server.script("/repos/o/r", Reply(body='{"v":1}', headers=(("Content-Type", JSON), ("ETag", '"e1"'))))
    server.script("/forbidden", Reply(403, '{"message":"Forbidden"}'))
    server.script("/broken", Reply(500, '{"message":"Server Error"}'))
    http_client = client(server.port, clock=lambda: now[0])
    read = ["api", "--cache", "60s", "--include", "repos/o/r"]

    first = http_client.run(read, None, 5)
    replay = http_client.run(["api", "--cache", "60s", "repos/o/r"], None, 5)
    other_etag = http_client.run([*read[:-1], "-H", 'If-None-Match: "e1"', "repos/o/r"], None, 5)
    now[0] += 61
    expired = http_client.run(read, None, 5)
    for path in ("forbidden", "broken"):
        for _ in range(2):
            http_client.run(["api", "--cache", "60s", path], None, 5)

    assert first.replayed is False
    assert replay.replayed is True and replay.stdout == '{"v":1}'
    assert other_etag.replayed is False
    assert expired.replayed is False and expired.stdout == first.stdout
    assert server.paths() == ["/repos/o/r"] * 3 + ["/forbidden"] * 2 + ["/broken"] * 2


def test_a_shorter_cache_ttl_refetches_an_entry_stored_under_a_longer_one(server: Server) -> None:
    now = [100.0]
    server.script("/repos/o/r", Reply(body='{"v":1}'), Reply(body='{"v":2}'))
    http_client = client(server.port, clock=lambda: now[0])

    http_client.run(["api", "--cache", "1h", "repos/o/r"], None, 5)
    now[0] += 2
    shorter = http_client.run(["api", "--cache", "1s", "repos/o/r"], None, 5)

    assert (shorter.replayed, shorter.stdout) == (False, '{"v":2}')
    assert server.paths() == ["/repos/o/r"] * 2


def test_a_longer_cache_ttl_replays_an_entry_stored_under_a_shorter_one(server: Server) -> None:
    now = [100.0]
    server.script("/repos/o/r", Reply(body='{"v":1}'), Reply(body='{"v":2}'))
    http_client = client(server.port, clock=lambda: now[0])

    http_client.run(["api", "--cache", "1s", "repos/o/r"], None, 5)
    now[0] += 2
    longer = http_client.run(["api", "--cache", "1h", "repos/o/r"], None, 5)

    assert (longer.replayed, longer.stdout) == (True, '{"v":1}')
    assert server.paths() == ["/repos/o/r"]


def test_a_zero_cache_ttl_neither_replays_nor_stores(server: Server) -> None:
    now = [100.0]
    server.script("/zero", Reply(body="old"), Reply(body="fresh"))
    http_client = client(server.port, clock=lambda: now[0])

    zero = http_client.run(["api", "--cache", "0s", "zero"], None, 5)
    cached = http_client.run(["api", "--cache", "1h", "zero"], None, 5)

    assert (zero.replayed, zero.stdout) == (False, "old")
    assert (cached.replayed, cached.stdout) == (False, "fresh")
    assert server.paths() == ["/zero"] * 2


def test_storing_one_entry_prunes_others_past_their_own_ttl(server: Server) -> None:
    now = [100.0]
    server.script("/a", Reply(body="a1"), Reply(body="a2"))
    server.script("/b", Reply(body="b1"))
    http_client = client(server.port, clock=lambda: now[0])

    http_client.run(["api", "--cache", "1s", "a"], None, 5)
    now[0] += 2
    http_client.run(["api", "--cache", "1s", "b"], None, 5)
    later = http_client.run(["api", "--cache", "1h", "a"], None, 5)

    assert (later.replayed, later.stdout) == (False, "a2")
    assert server.paths() == ["/a", "/b", "/a"]


def test_reads_revalidating_a_changing_etag_keep_one_cache_entry(server: Server) -> None:
    now = [100.0]
    server.script("/a", *(Reply(body=f"a{n}", headers=(("Content-Type", JSON), ("ETag", f'"e{n}"'))) for n in range(64)))
    http_client = client(server.port, clock=lambda: now[0])

    etag = None
    for n in range(64):
        sent = [] if etag is None else ["-H", f"If-None-Match: {etag}"]
        result = http_client.run(["api", "--cache", "60s", *sent, "a"], None, 5)
        assert result.stdout == f"a{n}"
        etag = f'"e{n}"'
        now[0] += 61

    assert len(http_client._cache) == 1


def test_app_account_uses_its_app_token_and_others_use_the_login(server: Server, tmp_path: Path) -> None:
    gh = FakeGh()
    http_client = client(server.port, gh, app_dir(tmp_path))

    http_client.run(["api", "repos/acme/r"], "acme", 5)
    http_client.run(["api", "repos/other/r"], "other", 5)
    http_client.run(["api", "repos/o/r"], None, 5)

    assert [server.header(i, "Authorization") for i in range(3)] == [
        ["token app-token"],
        ["token login-1"],
        ["token login-1"],
    ]
    assert gh.calls == 1


def test_a_401_on_the_login_token_refreshes_it_and_retries_once(server: Server) -> None:
    server.script("/repos/o/r", Reply(401, '{"message":"Bad credentials"}'), Reply(body="{}"))
    gh = FakeGh(["login-1", "login-2"])
    http_client = client(server.port, gh)

    result = http_client.run(["api", "repos/o/r"], None, 5)

    assert result.returncode == 0
    assert [server.header(i, "Authorization") for i in range(2)] == [["token login-1"], ["token login-2"]]
    assert gh.calls == 2


def test_a_401_after_another_worker_refreshed_the_login_keeps_the_fresh_token(server: Server) -> None:
    arrived, release = threading.Event(), threading.Event()
    rejected = Reply(401, '{"message":"Bad credentials"}')
    server.script("/repos/o/a", rejected, Reply())
    server.script("/repos/o/b", replace(rejected, arrived=arrived, hold=release), Reply())
    lookups: list[str] = []

    def gh(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        lookups.append("lookup")
        if len(lookups) > 2:
            return subprocess.CompletedProcess(argv, 1, "", "gh: not logged in")
        return subprocess.CompletedProcess(argv, 0, ["old", "new"][len(lookups) - 1] + "\n", "")

    http_client = client(server.port, gh)
    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(http_client.run, ["api", "repos/o/b"], None, 5)
        assert arrived.wait(5), "the held read never reached the server"
        first = http_client.run(["api", "repos/o/a"], None, 5)
        release.set()
        second = held.result(5)

    assert [first.returncode, second.returncode] == [0, 0]
    assert len(lookups) == 2


@pytest.mark.parametrize("status", [200, 304, 401, 403, 404, 500])
def test_the_token_never_reaches_output(server: Server, status: int) -> None:
    server.script("/repos/o/r", Reply(status, '{"message":"m"}'))
    http_client = client(server.port, FakeGh([SENTINEL]))

    result = http_client.run(["api", "--include", "repos/o/r"], None, 5)

    assert server.header(0, "Authorization") == [f"token {SENTINEL}"]
    assert SENTINEL not in result.stdout + result.stderr + repr(result)
    assert SENTINEL not in repr(http_client) + repr(http_client._tokens)


def test_the_token_never_reaches_failure_output(server: Server) -> None:
    unresolved = client(0, FakeGh([SENTINEL]), connect=unresolvable).run(["api", "repos/o/r"], None, 5)
    server.script("/slow", Reply(body="x", trickle=True))
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        client(server.port, FakeGh([SENTINEL])).run(["api", "slow"], None, 0.2)

    assert unresolved.stderr.startswith("error connecting")
    assert SENTINEL not in unresolved.stdout + unresolved.stderr + repr(unresolved)
    assert SENTINEL not in str(raised.value) + repr(raised.value)


ERRORS = [
    (401, (), '{"message":"Bad credentials","documentation_url":"https://docs.github.com/rest"}',
     "gh: Bad credentials (HTTP 401)\n", False),
    (403, (("X-RateLimit-Remaining", "0"),),
     '{"message":"API rate limit exceeded for installation ID 1."}',
     "gh: API rate limit exceeded for installation ID 1. (HTTP 403)\n", True),
    (403, (), '{"message":"You have exceeded a secondary rate limit. Please wait."}',
     "gh: You have exceeded a secondary rate limit. Please wait. (HTTP 403)\n", True),
    (404, (), '{"message":"Not Found","documentation_url":"https://docs.github.com"}',
     "gh: Not Found (HTTP 404)\n", False),
    (422, (), '{"message":"Validation Failed","errors":[{"resource":"Issue","message":"bad label"}]}',
     "gh: Validation Failed (HTTP 422)\n", False),
    (422, (), '{"errors":[{"message":"first"},"second"]}', "gh: first\nsecond\n", False),
    (422, (), '{"errors":[{"message":"first"},{}]}', "gh: first\nfirst\n", False),
    (422, (), '{"message":"m","errors":[{"message":2}]}', "gh: m (HTTP 422)\n", False),
    (422, (), "null", "gh: HTTP 422\n", False),
    (422, (), '{"message":"Validation Failed","errors":"Head sha can\'t be blank"}',
     "gh: Head sha can't be blank (Validation Failed)\n", False),
    (429, (("Retry-After", "30"),), '{"message":"Too many requests"}',
     "gh: Too many requests (HTTP 429)\n", True),
    (500, (), '{"message":"Server Error"}', "gh: Server Error (HTTP 500)\n", False),
    (502, (("Content-Type", "text/html"),), "<html>Bad Gateway</html>", "gh: HTTP 502\n", False),
    (404, (("Content-Type", "text/plain"),), '{"message":"Not Found"}', "gh: HTTP 404\n", False),
]


@pytest.mark.parametrize(("status", "headers", "body", "stderr", "limited"), ERRORS)
def test_http_errors_print_like_gh(
    server: Server, status: int, headers: tuple[tuple[str, str], ...], body: str, stderr: str, limited: bool
) -> None:
    content_type = () if any(n == "Content-Type" for n, _ in headers) else (("Content-Type", JSON),)
    server.script("/repos/o/r", Reply(status, body, (*content_type, *headers)))
    http_client = client(server.port)

    result = http_client.run(["api", "--include", "repos/o/r"], None, 5)
    gh_stdout = result.stdout.replace("HTTP/1.1", "HTTP/2.0", 1)

    assert (result.returncode, result.stderr) == (1, stderr)
    assert result.stdout.startswith(f"HTTP/1.1 {status} ") and result.stdout.endswith(f"\r\n\r\n{body}")
    assert rate_limited(status, gh_stdout, result.stderr) is limited
    assert _included_response(result.stdout)[0] == status
    in_stderr = github_actions._HTTP_STATUS.search(result.stderr)
    assert (int(in_stderr.group(1)) if in_stderr else None) == (status if "(HTTP" in stderr else None)
    assert _status_code(result.stderr) == (status if "HTTP" in stderr else None)
    assert http_client.run(["api", "repos/o/r"], None, 5).stdout == body


@pytest.mark.parametrize(
    "body", ["not json", "[1]", '"s"', '{"message":1}', '{"errors":[{"message":2}]}', "NaN", '{"message":NaN}']
)
def test_json_errors_gh_cannot_parse_are_left_to_gh(server: Server, body: str) -> None:
    server.script("/repos/o/r", Reply(422, body))

    assert client(server.port).run(["api", "--include", "repos/o/r"], None, 5) is None
    assert server.paths() == ["/repos/o/r"]


def test_success_exits_zero_with_the_body_only(server: Server) -> None:
    server.script("/repos/o/r", Reply(body='{"id":1}'))

    result = client(server.port).run(["api", "repos/o/r"], None, 5)

    assert (result.returncode, result.stdout, result.stderr, result.replayed) == (0, '{"id":1}', "", False)


def test_a_read_without_include_still_hands_back_the_rate_limit_headers(server: Server) -> None:
    rate = (("X-RateLimit-Limit", "5000"), ("X-RateLimit-Remaining", "4321"), ("X-RateLimit-Reset", "1800000000"))
    server.script("/repos/acme/widgets/pulls/1", Reply(body='{"id":1}', headers=(("Content-Type", JSON), *rate)))

    result = client(server.port).run(["api", "repos/acme/widgets/pulls/1"], None, 5)

    assert result.stdout == '{"id":1}'
    assert result.rate_headers == {
        "x-ratelimit-limit": "5000",
        "x-ratelimit-remaining": "4321",
        "x-ratelimit-reset": "1800000000",
    }


def test_connection_refused_is_left_to_gh() -> None:
    assert client(0, connect=refused).run(["api", "repos/o/r"], None, 5) is None


def test_dns_failure_prints_like_gh() -> None:
    result = client(0, connect=unresolvable).run(["api", "repos/o/r"], None, 5)

    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n"
    )


def test_parse_api_read_takes_the_servable_flags() -> None:
    read = parse_api_read(
        ["api", "--cache", "1m30s", "--include", "-H", "If-None-Match:  x ", "--header=Accept: a/b",
         "-X", "GET", "--method=GET", "/repos/o/r?per_page=100"]
    )

    assert read == ApiRead(
        "repos/o/r?per_page=100", (("If-None-Match", "x"), ("Accept", "a/b")), True, 90.0
    )


@pytest.mark.parametrize(
    "args",
    [
        ["pr", "view", "1"],
        ["api"],
        ["api", "repos/o/a", "repos/o/b"],
        ["api", "graphql"],
        ["api", "repos/{owner}/r"],
        ["api", "https://api.github.com/repos/o/r"],
        ["api", "repos/o r"],
        ["api", "repos/ö/r"],
        ["api", "-f", "x=1", "repos/o/r"],
        ["api", "-F", "x=1", "repos/o/r"],
        ["api", "--jq", ".x", "repos/o/r"],
        ["api", "--input", "f", "repos/o/r"],
        ["api", "-X", "POST", "repos/o/r"],
        ["api", "--method=PATCH", "repos/o/r"],
        ["api", "-H", "NoColon", "repos/o/r"],
        ["api", "-H", "Bad Name: x", "repos/o/r"],
        ["api", "-H", "Accept-Encoding: br", "repos/o/r"],
        ["api", "graphql", "-H", "Content-Length: 3", "-f", "query={ a }"],
        ["api", "--cache", "1.5h", "repos/o/r"],
        ["api", "repos/o/r", "--cache"],
    ],
)
def test_unservable_argv_is_left_to_gh(server: Server, args: list[str]) -> None:
    assert parse_api_read(args) is None
    assert client(server.port).run(args, None, 5) is None
    assert server.requests == []


@pytest.mark.parametrize(
    "environ",
    [{"GH_HOST": "github.example.com"}, {"HTTPS_PROXY": "http://proxy:1"}, {"all_proxy": "socks5://p:1"}],
)
def test_hosts_and_proxies_are_left_to_gh(server: Server, environ: dict[str, str]) -> None:
    assert client(server.port, environ=environ).run(["api", "repos/o/r"], None, 5) is None
    assert server.requests == []


def test_redirects_and_missing_tokens_are_left_to_gh(server: Server) -> None:
    server.script("/repos/o/r", Reply(301, "", (("Location", "https://api.github.com/repositories/1"),)))

    assert client(server.port).run(["api", "repos/o/r"], None, 5) is None
    assert client(server.port, FakeGh(returncode=1)).run(["api", "repos/o/other"], None, 5) is None
    assert server.paths() == ["/repos/o/r"]


def test_a_trust_store_that_cannot_verify_github_is_left_to_gh() -> None:
    def unverifiable(timeout: float) -> http.client.HTTPConnection:
        raise ssl.SSLCertVerificationError(1, "certificate verify failed: unable to get local issuer certificate")

    assert client(0, connect=unverifiable).run(["api", "repos/o/r"], None, 5) is None


def test_github_host_set_to_github_dot_com_is_served(server: Server) -> None:
    result = client(server.port, environ={"GH_HOST": "github.com"}).run(["api", "repos/o/r"], None, 5)

    assert json.loads(result.stdout) == {}


QUERY = 'query($owner: String!) { a(x: "<&>") }'


def test_a_graphql_query_posts_the_body_gh_marshals(server: Server) -> None:
    server.script("/graphql", Reply(body='{"data":{"a":1}}'))
    args = [
        "api", "graphql", "-f", f"query={QUERY}", "-f", "owner=o", "-F", "n=5", "-F", "flag=true",
        "-F", "nil=null", "-F", "big=99999999999999999999", "-F", "max=9223372036854775807",
        "-F", "over=9223372036854775808", "-F", "signed=+3", "-F", "neg=-07", "-f", "raw=5",
        "-f", "operationName=Op", "-f", "esc=\u2028\x01\x7fé", "--field=word=false", "--raw-field=t=true",
    ]

    result = client(server.port).run(args, None, 5)

    assert (result.returncode, result.stdout, result.stderr) == (0, '{"data":{"a":1}}', "")
    assert server.paths() == ["/graphql"]
    assert server.bodies == [(
        "POST",
        b'{"operationName":"Op","query":"query($owner: String!) { a(x: \\"\\u003c\\u0026\\u003e\\") }",'
        b'"variables":{"big":"99999999999999999999","esc":"\\u2028\\u0001\x7f\xc3\xa9","flag":true,'
        b'"max":9223372036854775807,"n":5,"neg":-7,"nil":null,"over":"9223372036854775808",'
        b'"owner":"o","raw":"5","signed":3,"t":"true","word":false}}',
    )]
    assert server.header(0, "Content-Type") == [JSON]
    assert server.header(0, "Accept") == ["*/*"]


def test_a_graphql_query_without_variables_sends_no_variables_key(server: Server) -> None:
    client(server.port).run(["api", "-X", "POST", "graphql", "-f", "query={ viewer { login } }"], None, 5)

    assert server.bodies == [("POST", b'{"query":"{ viewer { login } }"}')]


def test_a_given_content_type_replaces_the_json_default(server: Server) -> None:
    client(server.port).run(["api", "graphql", "-H", "Content-Type: text/x", "-f", "query={ a }"], None, 5)

    assert server.header(0, "Content-Type") == ["text/x"]


def test_graphql_bodies_key_the_cache(server: Server) -> None:
    server.script("/graphql", Reply(body='{"data":1}'), Reply(body='{"data":2}'))
    http_client = client(server.port)
    read = ["api", "--cache", "60s", "graphql", "-f", "query={ a }"]

    first = http_client.run(read, None, 5)
    other = http_client.run([*read, "-f", "x=1"], None, 5)
    again = http_client.run(read, None, 5)

    assert (first.stdout, other.stdout, again.stdout, again.replayed) == ('{"data":1}', '{"data":2}', '{"data":1}', True)
    assert server.paths() == ["/graphql"] * 2


GRAPHQL_ERRORS = [
    ('{"data":{"a":1},"errors":[{"message":"x","type":"NOT_FOUND"}]}', 1, "gh: x\n"),
    ('{"errors":[{"message":"first"},"second"]}', 1, "gh: first\nsecond\n"),
    ('{"message":"m"}', 1, "gh: m (HTTP 200)\n"),
    ('{"data":{"a":1}}', 0, ""),
    ('{"data":{"a":1},"errors":[]}', 0, ""),
    ("null", 0, ""),
]


@pytest.mark.parametrize(("body", "returncode", "stderr"), GRAPHQL_ERRORS)
def test_graphql_errors_in_a_200_print_like_gh(server: Server, body: str, returncode: int, stderr: str) -> None:
    server.script("/graphql", Reply(body=body))

    result = client(server.port).run(["api", "graphql", "-f", "query={ a }"], None, 5)

    assert (result.returncode, result.stdout, result.stderr) == (returncode, body, stderr)


def test_a_graphql_200_that_is_not_json_is_printed_as_is(server: Server) -> None:
    server.script("/graphql", Reply(body='{"errors":[{"message":"x"}]}', headers=(("Content-Type", "text/plain"),)))

    result = client(server.port).run(["api", "graphql", "-f", "query={ a }"], None, 5)

    assert (result.returncode, result.stderr) == (0, "")


def test_a_graphql_200_gh_cannot_parse_is_left_to_gh(server: Server) -> None:
    server.script("/graphql", Reply(body="[1]"))

    assert client(server.port).run(["api", "graphql", "-f", "query={ a }"], None, 5) is None


@pytest.mark.parametrize(
    "args",
    [
        ["api", "graphql", "-f", "query=mutation { x }"],
        ["api", "graphql", "-f", "query=subscription { x }"],
        ["api", "graphql", "-F", "query=5"],
        ["api", "graphql", "-f", "operationName=Op"],
        ["api", "graphql", "-f", "query={ a }", "-F", "x=@file"],
        ["api", "graphql", "-f", "query={ a }", "-F", "x={owner}"],
        ["api", "graphql", "-f", "query={ a }", "-F", "x=:repo"],
        ["api", "graphql", "-f", "query={ a }", "-f", "x=1", "-F", "x=2"],
        ["api", "graphql", "-f", "query={ a }", "-f", "query={ b }"],
        ["api", "graphql", "-f", "query={ a }", "-f", "a[]=1"],
        ["api", "graphql", "-f", "query={ a }", "-f", "a[b]=1"],
        ["api", "graphql", "-f", "query={ a }", "-f", "noequals"],
        ["api", "graphql", "-f", "query={ a }", "-f", "=1"],
        ["api", "graphql", "-f", "query={ a }", "-fx=1"],
        ["api", "graphql", "-f", "query={ a }", "-f", "s=\udcff"],
        ["api", "graphql", "-f"],
        ["api", "-X", "GET", "graphql", "-f", "query={ a }"],
        ["api", "--paginate", "graphql", "-f", "query={ a }"],
        ["api", "/graphql", "-f", "query={ a }"],
        ["api", "--paginate", "--include", "repos/o/r"],
        ["api", "--paginate=true", "repos/o/r"],
        ["api", "repos/:owner/r"],
        ["api", "repos/o/:branch"],
    ],
)
def test_unservable_graphql_and_paginate_argv_is_left_to_gh(server: Server, args: list[str]) -> None:
    assert parse_api_read(args) is None
    assert client(server.port).run(args, None, 5) is None
    assert server.requests == []


def test_placeholder_lookalikes_in_typed_fields_stay_strings(server: Server) -> None:
    args = ["api", "graphql", "-f", "query={ a }", "-F", "a=:owners", "-F", "b={Owner}", "-f", "c={owner}"]

    client(server.port).run(args, None, 5)

    assert server.bodies[0][1] == b'{"query":"{ a }","variables":{"a":":owners","b":"{Owner}","c":"{owner}"}}'


@pytest.mark.parametrize(
    ("endpoint", "path"),
    [
        ("repos/o/r/issues", "repos/o/r/issues?per_page=100"),
        ("/repos/o/r/issues?state=all", "repos/o/r/issues?state=all&per_page=100"),
        ("repos/o/r/issues?per_page=5", "repos/o/r/issues?per_page=5"),
        ("repos/o/r/issues?x=1&per%5Fpage=5", "repos/o/r/issues?x=1&per%5Fpage=5"),
        ("repos/o/r/issues?per_page=", "repos/o/r/issues?per_page=&per_page=100"),
        ("repos/o/r/issues?per_page=&per_page=5", "repos/o/r/issues?per_page=&per_page=5&per_page=100"),
        ("repos/o/r/issues?per_page=5;x=1", "repos/o/r/issues?per_page=5;x=1&per_page=100"),
        ("repos/o/r/issues?per_page=5&x=%zz", "repos/o/r/issues?per_page=5&x=%zz&per_page=100"),
        ("repos/o/r/issues?", "repos/o/r/issues?&per_page=100"),
    ],
)
def test_paginate_adds_per_page_as_gh_does(endpoint: str, path: str) -> None:
    assert parse_api_read(["api", "--paginate", endpoint]) == ApiRead(path, (), False, None, paginate=True)


ISSUES = "/repos/o/r/issues?per_page=100"
PAGES = [ISSUES, "/repositories/1/issues?per_page=100&page=2", "/repositories/1/issues?per_page=100&page=3"]


def paged(server: Server, *bodies: str | Reply) -> None:
    for index, body in enumerate(bodies):
        reply = body if isinstance(body, Reply) else Reply(body=body)
        if index + 1 < len(bodies):
            target = f"https://api.github.com{PAGES[index + 1]}"
            links = f'<{target}>; rel="next", <https://api.github.com/x?page=9>; rel="last"'
            reply = replace(reply, headers=(*reply.headers, ("Link", links)))
        server.script(PAGES[index], reply)


def paginate(server: Server, **kwargs) -> object:
    return client(server.port, **kwargs).run(["api", "--paginate", "repos/o/r/issues"], None, 5)


def test_paginate_follows_link_and_merges_array_pages_like_gh(server: Server) -> None:
    paged(server, '[{"id":1},{"id":2}]', '[{"id":3}]', "[]")

    result = paginate(server)

    assert (result.returncode, result.stdout, result.stderr) == (0, '[{"id":1},{"id":2},{"id":3} ]', "")
    assert json.loads(result.stdout) == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert server.paths() == PAGES


def test_paginate_prints_object_pages_back_to_back(server: Server) -> None:
    paged(server, '{"a":1}', '{"b":[2]}')

    assert paginate(server).stdout == '{"a":1}{"b":[2]}'


def test_paginate_leaves_non_json_pages_unmerged(server: Server) -> None:
    text = (("Content-Type", "text/plain"),)
    paged(server, Reply(body="[1]", headers=text), Reply(body="[2]", headers=text))

    assert paginate(server).stdout == "[1][2]"


def test_a_page_failing_mid_run_prints_earlier_pages_and_exits_1(server: Server) -> None:
    paged(server, '[{"id":1}]', Reply(404, '{"message":"Not Found"}'))

    result = paginate(server)

    assert (result.returncode, result.stdout, result.stderr) == (
        1, '[{"id":1}{"message":"Not Found"}', "gh: Not Found (HTTP 404)\n"
    )


def test_a_5xx_page_mid_run_prints_its_html_and_the_status(server: Server) -> None:
    paged(server, '[{"id":1}]', Reply(502, "<html>Bad Gateway</html>", (("Content-Type", "text/html"),)))

    result = paginate(server)

    assert (result.returncode, result.stdout, result.stderr) == (1, '[{"id":1}<html>Bad Gateway</html>', "gh: HTTP 502\n")


def test_a_failing_first_page_stops_the_run(server: Server) -> None:
    paged(server, Reply(404, '{"message":"Not Found"}'), "[1]")

    result = paginate(server)

    assert (result.returncode, result.stdout) == (1, '{"message":"Not Found"}')
    assert server.paths() == [ISSUES]


def failing_after(port: int, calls: int, error: BaseException):
    made = [0]

    def connect(timeout: float) -> http.client.HTTPConnection:
        made[0] += 1
        if made[0] > calls:
            raise error
        return local(port)(timeout)

    return connect


@pytest.mark.parametrize("error", [ConnectionRefusedError(), socket.gaierror(8, "nodename")], ids=["refused", "dns"])
def test_a_transport_failure_mid_run_leaves_the_whole_read_to_gh(server: Server, error: BaseException) -> None:
    paged(server, Reply(body='[{"id":1}]', close=True), "[2]")

    assert paginate(server, connect=failing_after(server.port, 1, error)) is None


@pytest.mark.parametrize(
    "reply",
    [Reply(301, "", (("Location", "https://api.github.com/x"),)), Reply(422, "not json")],
    ids=["redirect", "unparseable-error"],
)
def test_a_page_gh_would_print_differently_mid_run_leaves_the_read_to_gh(server: Server, reply: Reply) -> None:
    paged(server, '[{"id":1}]', reply)

    assert paginate(server) is None


@pytest.mark.parametrize(
    "target", ["https://evil.example/repositories/1/issues?page=2", "http://api.github.com/x?page=2",
               "https://api.github.com/x y"],
)
def test_a_next_link_off_the_api_host_leaves_the_read_to_gh(server: Server, target: str) -> None:
    server.script(ISSUES, Reply(body="[1]", headers=(("Content-Type", JSON), ("Link", f'<{target}>; rel="next"'))))

    assert paginate(server) is None
    assert server.paths() == [ISSUES]


def test_a_cached_paginate_replays_every_page(server: Server) -> None:
    paged(server, "[1]", "[2]", "[3]")
    http_client = client(server.port)
    read = ["api", "--cache", "60s", "--paginate", "repos/o/r/issues"]

    first = http_client.run(read, None, 5)
    again = http_client.run(read, None, 5)

    assert (first.stdout, first.replayed) == ("[1,2,3]", False)
    assert (again.stdout, again.replayed) == ("[1,2,3]", True)
    assert server.paths() == PAGES


def test_a_refreshed_token_carries_to_later_pages(server: Server) -> None:
    paged(server, "[1]", "[2]")
    server.scripts[ISSUES].insert(0, Reply(401, '{"message":"Bad credentials"}'))
    gh = FakeGh(["login-1", "login-2"])

    result = paginate(server, gh=gh)

    assert result.stdout == "[1,2]"
    assert [server.header(i, "Authorization") for i in range(3)] == [
        ["token login-1"], ["token login-2"], ["token login-2"]
    ]
    assert gh.calls == 2


def test_concurrent_reads_reuse_pooled_connections(server: Server) -> None:
    together = threading.Barrier(8, timeout=5)
    opened: list[http.client.HTTPConnection] = []
    closed: list[http.client.HTTPConnection] = []

    class Counted(http.client.HTTPConnection):
        def close(self) -> None:
            closed.append(self)
            super().close()

    def connect(timeout: float) -> http.client.HTTPConnection:
        connection = Counted("127.0.0.1", server.port, timeout=timeout)
        opened.append(connection)
        if len(opened) <= 8:
            together.wait()
        return connection

    http_client = client(server.port, connect=connect)

    def read(n: int) -> int:
        return http_client.run(["api", f"repos/o/r/{n}"], None, 5).returncode

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(read, range(8))) == [0] * 8
        assert list(pool.map(read, range(8, 16))) == [0] * 8

    assert len(opened) == 8
    assert closed == []
    http_client.close()


def test_concurrent_logins_run_the_login_command_once() -> None:
    gh = FakeGh(delay=0.05)
    tokens = Tokens(("gh",), None, run=gh, now=lambda: NOW)
    together = threading.Barrier(8, timeout=5)

    def token(_: int) -> str | None:
        together.wait()
        return tokens.token(None, _Deadline(5))

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(token, range(8))) == ["login-1"] * 8
    assert gh.calls == 1
