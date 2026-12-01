from __future__ import annotations

import gzip
import http.client
import http.server
import json
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import github_actions
from lib.github_actions import rate_limited
from lib.github_app_token import Stored, token_path, write_token
from lib.github_http import ApiRead, GitHubHttp, Tokens, parse_api_read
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


@dataclass
class Server:
    port: int = 0
    connections: int = 0
    requests: list[tuple[str, list[tuple[str, str]]]] = field(default_factory=list)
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
        state = self.server.state
        state.requests.append((self.path, list(self.headers.items())))
        reply = state.next_reply(self.path)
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
    timeouts: list[float] = field(default_factory=list)

    def __call__(self, argv: list[str], *, timeout: float, **_: object) -> subprocess.CompletedProcess[str]:
        assert argv[-4:] == ["auth", "token", "--hostname", "github.com"]
        self.timeouts.append(timeout)
        time.sleep(self.delay)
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


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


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
    gh = FakeGh(delay=0.2)
    http_client = client(server.port, gh)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        http_client.run(["api", "repos/o/r"], None, 0.05)

    assert time.monotonic() - started < 0.15
    assert gh.timeouts and gh.timeouts[0] <= 0.05
    time.sleep(0.3)
    assert server.requests == []


def test_a_slow_name_lookup_spends_the_callers_deadline(server: Server) -> None:
    def slow(timeout: float) -> http.client.HTTPConnection:
        time.sleep(0.2)
        return local(server.port)(timeout)

    http_client = client(server.port, connect=slow)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        http_client.run(["api", "repos/o/r"], None, 0.05)

    assert time.monotonic() - started < 0.15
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


def test_connection_refused_is_left_to_gh() -> None:
    assert client(0, connect=local(closed_port())).run(["api", "repos/o/r"], None, 5) is None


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
        ["api", "--paginate", "repos/o/r"],
        ["api", "--jq", ".x", "repos/o/r"],
        ["api", "--input", "f", "repos/o/r"],
        ["api", "-X", "POST", "repos/o/r"],
        ["api", "--method=PATCH", "repos/o/r"],
        ["api", "-H", "NoColon", "repos/o/r"],
        ["api", "-H", "Bad Name: x", "repos/o/r"],
        ["api", "-H", "Accept-Encoding: br", "repos/o/r"],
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
